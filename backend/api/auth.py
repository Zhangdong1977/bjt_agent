"""Authentication API routes."""

import logging
import time
from datetime import timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select

from backend.api.deps import (
    DBSession,
    create_access_token,
    create_refresh_token,
    get_current_user,
    get_password_hash,
    get_token_claims,
    oauth2_scheme,
)
from backend.config import get_settings
from backend.services.quota_client import (
    private_cloud_forbidden,
    resolve_sub_agent_concurrency,
)
from backend.models import User
from backend.schemas.auth import (
    CaptchaResponse,
    LoginRequest,
    RegisterRequest,
    ResetPasswordRequest,
    SendSmsRequest,
    Token,
    UserResponse,
    VstoSsoRequest,
    RefreshTokenRequest,
)
from backend.services.captcha_service import generate_captcha, verify_captcha_with_reason
from backend.middleware.rate_limit import limiter

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/auth", tags=["Authentication"])

# 图形验证码失败原因 → 用户提示。区分"过期/失效"与"输错"：2026-10-07 生产案例
# 中用户把"图形验证码错误或已失效"的 400 理解为"短信收不到"，反复盲试近 1 小时。
_CAPTCHA_FAIL_DETAILS = {
    "missing_input": "请输入图形验证码",
    "expired": "图形验证码已过期，已为您刷新，请输入新图中的数字",
    "bad_token": "图形验证码已失效，已为您刷新，请输入新图中的数字",
    "mismatch": "图形验证码输入错误，请对照图片重新输入",
}


def _reject_bad_captcha(
    captcha_id: str | None, captcha_code: str | None, endpoint: str
) -> None:
    """校验图形验证码，失败时抛 400（detail 按原因区分）并留 WARNING 日志。

    2026-10-07 排查发现 verify 失败此前无任何日志（nginx 只见 400），无法区分
    过期/输错/令牌异常。日志 reason 可与 nginx access log（IP/时间）对齐定位。
    """
    ok, reason = verify_captcha_with_reason(captcha_id, captcha_code)
    if ok:
        return
    logger.warning("Captcha verify failed: endpoint=%s reason=%s", endpoint, reason)
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=_CAPTCHA_FAIL_DETAILS.get(reason, "图形验证码错误或已失效"),
    )

# 运营台认证端点。生产含 /prod-api，由 nginx 剥离前缀转后端 /aiCheckLogin；
# dev/pre-release 经 .env 的 OPERATE_API_BASE_URL 指 operate-two 直连(无 /prod-api)。
# 与 profile.py(aiCheckUpdatePwd) / operate_coupons.py 同源，统一用 settings.operate_api_base_url。


def external_auth_url() -> str:
    base_url = settings.operate_api_base_url.rstrip("/")
    if not base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="运营平台认证地址未配置",
        )
    return f"{base_url}/aiCheckLogin"


def _operate_headers() -> dict[str, str]:
    """运营平台 server-to-server 内部接口的共享密钥头。

    与 ``services/operate_recharge.py`` 的 ``_headers()`` 同源：复用
    ``OPERATE_INTERNAL_TOKEN``（须与 operate-two ``document.bocom.internalToken`` 同值）。
    """
    token = settings.operate_internal_token
    if not token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="运营平台内部接口共享密钥未配置",
        )
    return {"X-Internal-Token": token}


def _operate_url(path: str) -> str:
    base_url = settings.operate_api_base_url.rstrip("/")
    if not base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="运营平台认证地址未配置",
        )
    return f"{base_url}{path}"


def _clarify_sms_error(msg: str | None) -> str | None:
    """把上游透传文案里模糊的「验证码」明确为「短信验证码」。

    send-sms / register 透传这一步，本端图形验证码已校验通过，上游若再返回
    含「验证码」的错误，必指短信验证码。注册页同时有图形 + 短信两个验证码，
    原样透传「验证码有误」会让用户分不清是哪一个出错。已含「短信」或「图形」
    字样的原样返回，避免重复前缀 / 误改。
    """
    if not msg or "短信" in msg or "图形" in msg:
        return msg
    return msg.replace("验证码", "短信验证码")


MOCK_AUTH_ENABLED = False

MOCK_AUTH_RESPONSE = {
    "code": 200,
    "data": {
        "useCheck": 1,
        "interiorUser": 1,
        "concurrency": 2,
    },
}


@router.get("/captcha", response_model=CaptchaResponse)
@limiter.limit("30/minute")
async def get_captcha(request: Request) -> CaptchaResponse:
    """生成登录用 4 位图形验证码：返回签名 captcha_id + 内联 PNG data URL。

    前端用 ``image`` 直接渲染图片，登录时回传 ``captcha_id`` 与用户输入。
    """
    art = generate_captcha()
    return CaptchaResponse(
        captcha_id=art.captcha_id,
        image=art.image,
        expires_in=art.expires_in,
    )


@router.post("/login", response_model=Token)
@limiter.limit("100/minute")
async def login(request: Request, body: LoginRequest, db: DBSession) -> Token:
    """Login via external auth API and issue JWT tokens."""
    # 图形验证码先于外部认证校验，拦截暴力探测、避免无意义的外部调用
    _reject_bad_captcha(body.captcha_id, body.captcha_code, "login")
    if MOCK_AUTH_ENABLED:
        logger.warning("Using mock auth data (external API disabled)")
        ext_result = MOCK_AUTH_RESPONSE["data"]
        interior_user = ext_result["interiorUser"] == 1
        concurrency = resolve_sub_agent_concurrency(ext_result.get("concurrency"))
        external_user_id = None
        external_user_name = body.username
        external_nickname = None
        enterprise_name = None
    else:
        # Call external auth API
        try:
            async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
                resp = await client.post(
                    external_auth_url(),
                    json={"username": body.username, "password": body.password},
                )
        except httpx.RequestError as e:
            logger.error(f"External auth API request failed: {e}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="认证服务不可用，请稍后重试",
            )

        ext_data = resp.json()

        # External API returned error
        if ext_data.get("code") != 200:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=ext_data.get("msg", "认证失败"),
            )

        ext_result = ext_data.get("data", {})
        interior_user = ext_result.get("interiorUser", 0) == 1
        # 私有云模式统一覆盖为 private_cloud_sub_agent_concurrency（公有云不变）
        concurrency = resolve_sub_agent_concurrency(ext_result.get("concurrency"))
        # 运营台 aiCheckLogin 扩展返回的归属维度（userId/userName/enterpriseName），
        # 落库到本地 users + JWT claims，供 ai_usage_records 归属使用
        external_user_id = ext_result.get("userId")  # sys_user.user_id (bigint)
        external_user_name = ext_result.get("userName")
        external_nickname = ext_result.get("nickName")
        enterprise_name = ext_result.get("enterpriseName")

    # 维护模式：开启后拦截非内部用户的登录（内部用户仍可登录以便关闭维护）。
    # 只拦新登录，已在线会话不受影响。返回 503，前端 extractDetail 会把 detail
    # 渲染到登录错误位（"当前系统维护中"）。
    from backend.services.maintenance_service import get_maintenance_state

    _maintenance = await get_maintenance_state(db)
    if _maintenance.is_enabled and not interior_user:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="当前系统维护中",
        )

    # 系统对所有用户开放：不再依据 useCheck 拦截登录。
    # interiorUser 仍照常透传，内部/外部用户的功能差异保持不变。
    # Find or create local user
    result = await db.execute(select(User).where(User.username == body.username))
    user = result.scalar_one_or_none()

    if user is None:
        user = User(
            username=body.username,
            email=f"{body.username}@aibjt",
            password_hash=get_password_hash("external_auth"),
        )
        db.add(user)
        await db.flush()
        await db.refresh(user)

    # 同步运营台返回的归属维度（每次登录刷新，企业名/userId 可能变动）
    user.external_user_id = external_user_id
    user.enterprise_name = enterprise_name
    user.interior_user = interior_user
    if external_nickname:
        user.nickname = external_nickname
    if enterprise_name and not user.company:
        user.company = enterprise_name
    # 必须先于返回 Token 提交：FastAPI yield 依赖在响应发出后才 teardown commit，
    # 负载均衡多节点下前端紧接着的 GET /api/auth/me 会在另一节点查不到刚创建的新用户而 401
    await db.commit()

    # Create tokens with claims
    token_data = {
        "sub": user.id,
        "interior_user": interior_user,
        "concurrency": concurrency,
        # 用量归属透传（可选，主要是落库后由 SubAgentExecutor 反查本地 User）
        "external_user_id": external_user_id,
        "enterprise_name": enterprise_name,
        "user_name": external_user_name or body.username,
    }

    access_token = create_access_token(
        data=token_data,
        expires_delta=timedelta(minutes=settings.access_token_expire_minutes),
    )
    refresh_token = create_refresh_token(
        data=token_data,
        expires_delta=timedelta(days=settings.refresh_token_expire_days),
    )

    return Token(access_token=access_token, refresh_token=refresh_token)


@router.post("/vsto-sso", response_model=Token)
@limiter.limit("30/minute")
async def vsto_sso(request: Request, body: VstoSsoRequest, db: DBSession) -> Token:
    """用 VSTO 登录态票据兑换 bjt-agent 自身 JWT。

    票据不经过 URL，由 Word WebView2 消息桥交给页面后立即 POST 到本接口；
    本接口再以服务间共享密钥向 operate-two 验证，浏览器无法自行伪造用户身份。
    """
    try:
        async with httpx.AsyncClient(
            timeout=settings.operate_api_timeout_seconds,
            trust_env=False,
        ) as client:
            resp = await client.post(
                _operate_url("/aiCheckSso"),
                headers=_operate_headers(),
                json={"ticket": body.ticket},
            )
    except httpx.RequestError as exc:
        logger.error("VSTO SSO verification request failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="认证服务不可用，请稍后重试",
        ) from exc

    try:
        ext_data = resp.json()
    except ValueError as exc:
        logger.error("VSTO SSO verification returned non-JSON response: %s", resp.status_code)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="认证服务响应异常",
        ) from exc
    if ext_data.get("code") != 200:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=ext_data.get("msg", "插件登录状态已失效，请重新登录插件"),
        )

    ext_result = ext_data.get("data") or {}
    username = str(ext_result.get("userName") or "").strip()
    if not username:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="认证服务未返回用户账号",
        )

    interior_user = ext_result.get("interiorUser", 0) == 1
    # 私有云模式统一覆盖为 private_cloud_sub_agent_concurrency（公有云不变）
    concurrency = resolve_sub_agent_concurrency(ext_result.get("concurrency"))
    external_user_id = ext_result.get("userId")
    external_nickname = ext_result.get("nickName")
    enterprise_name = ext_result.get("enterpriseName")

    from backend.services.maintenance_service import get_maintenance_state

    maintenance = await get_maintenance_state(db)
    if maintenance.is_enabled and not interior_user:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="当前系统维护中",
        )

    result = await db.execute(select(User).where(User.username == username))
    user = result.scalar_one_or_none()
    if user is None:
        user = User(
            username=username,
            email=f"{username}@aibjt",
            password_hash=get_password_hash("external_auth"),
        )
        db.add(user)
        await db.flush()
        await db.refresh(user)

    user.external_user_id = external_user_id
    user.enterprise_name = enterprise_name
    user.interior_user = interior_user
    if external_nickname:
        user.nickname = external_nickname
    if enterprise_name and not user.company:
        user.company = enterprise_name
    await db.commit()

    token_data = {
        "sub": user.id,
        "interior_user": interior_user,
        "concurrency": concurrency,
        "external_user_id": external_user_id,
        "enterprise_name": enterprise_name,
        "user_name": username,
    }
    access_token = create_access_token(
        data=token_data,
        expires_delta=timedelta(minutes=settings.access_token_expire_minutes),
    )
    refresh_token = create_refresh_token(
        data=token_data,
        expires_delta=timedelta(days=settings.refresh_token_expire_days),
    )
    return Token(access_token=access_token, refresh_token=refresh_token)


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(
    request: Request,
    db: DBSession,
    current_user: User = Depends(get_current_user),
) -> UserResponse:
    """Get current user information with auth claims."""
    token = await oauth2_scheme(request)
    claims = get_token_claims(token)

    return UserResponse(
        id=current_user.id,
        username=current_user.username,
        email=current_user.email,
        created_at=current_user.created_at,
        nickname=current_user.nickname,
        city=current_user.city,
        company=current_user.company or current_user.enterprise_name,
        bidding_industries=current_user.bidding_industries,
        interior_user=claims["interior_user"],
        concurrency=claims["concurrency"],
    )


@router.post("/refresh")
async def refresh_token(request: RefreshTokenRequest, db: DBSession) -> Token:
    """Refresh access token using refresh token."""
    from jose import JWTError, jwt

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="登录状态已失效，请重新登录",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        payload = jwt.decode(
            request.refresh_token,
            settings.secret_key,
            algorithms=[settings.algorithm],
        )
        user_id: str = payload.get("sub")
        token_type: str = payload.get("type")

        if user_id is None or token_type != "refresh":
            raise credentials_exception

        # Propagate claims from refresh token
        interior_user = payload.get("interior_user", False)
        # 私有云模式统一覆盖：治愈部署前签发、经 refresh 链透传的旧 concurrency 值
        concurrency = resolve_sub_agent_concurrency(payload.get("concurrency"))
    except JWTError:
        raise credentials_exception

    # Verify user exists
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise credentials_exception

    token_data = {
        "sub": user.id,
        "interior_user": interior_user,
        "concurrency": concurrency,
    }

    access_token = create_access_token(
        data=token_data,
        expires_delta=timedelta(minutes=settings.access_token_expire_minutes),
    )
    new_refresh_token = create_refresh_token(
        data=token_data,
        expires_delta=timedelta(days=settings.refresh_token_expire_days),
    )

    return Token(access_token=access_token, refresh_token=new_refresh_token)


@router.post("/send-sms")
@limiter.limit("1/minute")
@private_cloud_forbidden("短信验证码")
async def send_sms(request: Request, body: SendSmsRequest) -> dict:
    """站内注册·下发短信验证码。

    先校验图形验证码（防刷短信，复用登录同款 captcha 体系），再转发到运营平台
    ``/aiGetCode``（明文 + X-Internal-Token）。运营平台内部已含 60 秒冷却，
    此处再叠 ``1/minute`` 限流做双保险。
    """
    _reject_bad_captcha(body.captcha_id, body.captcha_code, "send-sms")
    # 手机号脱敏（中间4位），仅用于日志
    masked_phone = body.phone[:3] + "****" + body.phone[7:] if len(body.phone) == 11 else body.phone
    started_at = time.monotonic()
    try:
        async with httpx.AsyncClient(
            timeout=settings.operate_api_timeout_seconds, trust_env=False
        ) as client:
            resp = await client.post(
                _operate_url("/aiGetCode"),
                json={"account": body.phone},
                headers=_operate_headers(),
            )
    except httpx.RequestError as e:
        logger.error(
            "Send-sms upstream request failed: phone=%s timeout=%ss err=%s",
            masked_phone, settings.operate_api_timeout_seconds, e,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="短信服务不可用，请稍后重试",
        )

    data = resp.json()
    if data.get("code") != 200:
        # 透传运营平台消息（如"请X秒后重新发送短信！"）；模糊的「验证码」明确为短信验证码
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_clarify_sms_error(data.get("msg")) or "验证码发送失败",
        )
    logger.info(
        "Send-sms forwarded ok: phone=%s cost=%dms",
        masked_phone, int((time.monotonic() - started_at) * 1000),
    )
    return {"message": data.get("msg", "验证码已发送")}


@router.post("/register")
@limiter.limit("5/minute")
@private_cloud_forbidden("站内注册")
async def register(request: Request, body: RegisterRequest) -> dict:
    """站内注册。先校验图形验证码，再转发到运营平台 ``/aiRegister``。

    运营平台注册成功即置 ``use_check=1``（注册即开通），用户随后可用手机号+密码
    通过 ``/auth/login`` 登录。本端不自动登录——回到登录 tab 手动登录，流程清晰。
    """
    _reject_bad_captcha(body.captcha_id, body.captcha_code, "register")
    payload = {
        # RegisterBody 约定：account=账号(手机号)、username=昵称
        "account": body.phone,
        "username": body.nickname,
        "verificationCode": body.sms_code,
        "password": body.password,
    }
    try:
        async with httpx.AsyncClient(
            timeout=settings.operate_api_timeout_seconds, trust_env=False
        ) as client:
            resp = await client.post(
                _operate_url("/aiRegister"),
                json=payload,
                headers=_operate_headers(),
            )
    except httpx.RequestError as e:
        logger.error("Register upstream request failed: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="注册服务不可用，请稍后重试",
        )

    data = resp.json()
    if data.get("code") != 200:
        # 透传：手机号已注册 / 短信验证码有误 / 密码强度不足 等；
        # 模糊的「验证码」明确为短信验证码（图形验证码本端已先行校验）
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_clarify_sms_error(data.get("msg")) or "注册失败",
        )
    return {"message": "注册成功，请登录"}


@router.post("/send-reset-sms")
@limiter.limit("1/minute")
@private_cloud_forbidden("短信验证码")
async def send_reset_sms(request: Request, body: SendSmsRequest) -> dict:
    """重置密码·下发短信验证码。

    与 ``/auth/send-sms``（注册发码）镜像：先校验图形验证码防刷短信，再转发到运营平台
    ``/aiGetResetCode``。区别仅在运营平台侧——``/aiGetCode`` 要求手机号未注册、
    ``/aiGetResetCode`` 要求已注册。复用 ``SendSmsRequest``（字段一致：
    phone/captcha_id/captcha_code）。
    """
    _reject_bad_captcha(body.captcha_id, body.captcha_code, "send-reset-sms")
    masked_phone = body.phone[:3] + "****" + body.phone[7:] if len(body.phone) == 11 else body.phone
    started_at = time.monotonic()
    try:
        async with httpx.AsyncClient(
            timeout=settings.operate_api_timeout_seconds, trust_env=False
        ) as client:
            resp = await client.post(
                _operate_url("/aiGetResetCode"),
                json={"account": body.phone},
                headers=_operate_headers(),
            )
    except httpx.RequestError as e:
        logger.error(
            "Send-reset-sms upstream request failed: phone=%s timeout=%ss err=%s",
            masked_phone, settings.operate_api_timeout_seconds, e,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="短信服务不可用，请稍后重试",
        )

    data = resp.json()
    if data.get("code") != 200:
        # 透传：该手机号未注册 / 短信码有误 / 冷却中等；模糊的「验证码」明确为短信验证码
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_clarify_sms_error(data.get("msg")) or "验证码发送失败",
        )
    logger.info(
        "Send-reset-sms forwarded ok: phone=%s cost=%dms",
        masked_phone, int((time.monotonic() - started_at) * 1000),
    )
    return {"message": data.get("msg", "验证码已发送")}


@router.post("/reset-password")
@limiter.limit("5/minute")
@private_cloud_forbidden("短信重置密码")
async def reset_password(request: Request, body: ResetPasswordRequest) -> dict:
    """重置密码（未登录·凭短信验证码）。转发到运营平台 ``/aiResetPwd``。

    运营平台校验短信码后重置 sys_user.password（与 ``aiCheckUpdatePwd`` 同库同字段）。
    重置不要求图形验证码——发码时已校验，此处以短信码作为身份凭证。
    """
    payload = {
        # 与 /aiRegister 字段约定一致：account=手机号、verificationCode=短信码
        "account": body.phone,
        "verificationCode": body.sms_code,
        "password": body.new_password,
        "confirmPassword": body.confirm_new_password,
    }
    try:
        async with httpx.AsyncClient(
            timeout=settings.operate_api_timeout_seconds, trust_env=False
        ) as client:
            resp = await client.post(
                _operate_url("/aiResetPwd"),
                json=payload,
                headers=_operate_headers(),
            )
    except httpx.RequestError as e:
        logger.error("Reset-password upstream request failed: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="重置服务不可用，请稍后重试",
        )

    data = resp.json()
    if data.get("code") != 200:
        # 透传：短信验证码有误 / 新密码不能与旧密码相同 / 密码强度不足 / 该手机号未注册 等
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=data.get("msg") or "重置失败",
        )
    return {"message": "重置成功，请登录"}
