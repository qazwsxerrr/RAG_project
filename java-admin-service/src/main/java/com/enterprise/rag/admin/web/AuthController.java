package com.enterprise.rag.admin.web;

import com.enterprise.rag.admin.identity.RedisRevocationSync;
import com.enterprise.rag.admin.identity.UserMappingService;
import com.enterprise.rag.admin.identity.UserMappingService.MappedIdentity;
import com.nimbusds.jose.jwk.JWKSet;
import com.nimbusds.jose.jwk.RSAKey;
import jakarta.servlet.http.Cookie;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import jakarta.servlet.http.HttpSession;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.env.Environment;
import org.springframework.http.HttpStatus;
import org.springframework.security.core.Authentication;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.security.core.context.SecurityContext;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.security.oauth2.client.OAuth2AuthorizeRequest;
import org.springframework.security.oauth2.client.OAuth2AuthorizedClient;
import org.springframework.security.oauth2.client.OAuth2AuthorizedClientManager;
import org.springframework.security.oauth2.client.authentication.OAuth2AuthenticationToken;
import org.springframework.security.oauth2.client.oidc.userinfo.OidcUserRequest;
import org.springframework.security.oauth2.client.oidc.userinfo.OidcUserService;
import org.springframework.security.oauth2.core.OAuth2AuthenticationException;
import org.springframework.security.oauth2.core.OAuth2AuthorizationException;
import org.springframework.security.oauth2.core.oidc.user.OidcUser;
import org.springframework.security.oauth2.jose.jws.SignatureAlgorithm;
import org.springframework.security.oauth2.jwt.JwsHeader;
import org.springframework.security.oauth2.jwt.JwtClaimsSet;
import org.springframework.security.oauth2.jwt.JwtEncoder;
import org.springframework.security.oauth2.jwt.JwtEncoderParameters;
import org.springframework.security.web.context.HttpSessionSecurityContextRepository;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.util.UriComponentsBuilder;

import java.io.IOException;
import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.*;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.locks.ReentrantLock;
import java.util.stream.Collectors;

@RestController
public class AuthController {

    private static final Logger log = LoggerFactory.getLogger(AuthController.class);
    private static final Set<String> ALLOWED_SCOPES = Set.of("model:llm", "model:embedding", "model:rerank", "model:vlm");

    private final UserMappingService userMappingService;
    private final JwtEncoder jwtEncoder;
    private final RSAKey rsaKey;
    private final JWKSet publicJwkSet;
    private final Environment env;
    private final OAuth2AuthorizedClientManager authorizedClientManager;
    private final OidcUserService oidcUserService;
    private final RedisRevocationSync redisRevocationSync;
    private final ConcurrentHashMap<String, SessionLockEntry> sessionRefreshLocks = new ConcurrentHashMap<>();
    private final ConcurrentHashMap<String, UserCommitLockEntry> userCommitLocks = new ConcurrentHashMap<>();

    private static final class SessionLockEntry {
        final ReentrantLock lock = new ReentrantLock();
        int refs = 0;
        volatile boolean loggedOut = false;
    }

    private static final class UserCommitLockEntry {
        final ReentrantLock lock = new ReentrantLock();
        int refs = 0;
        long nextOrder = 0L;          // 每次进入远端刷新前分配的单调递增请求序号
        long lastCommittedOrder = 0L; // 最近一次成功提交（即使无权限变更）所达到的最高请求序号
        long revocationEpoch = 0L;    // 独立撤权/变更屏障：任意撤权或变更递增，淘汰此前所有在途请求
    }

    @Value("${rag.oidc.end-session-uri:http://localhost:8180/realms/enterprise-rag/protocol/openid-connect/logout}")
    private String oidcEndSessionUri;
    @Value("${spring.security.oauth2.client.registration.corp-sso.client-id:rag-admin-service}")
    private String oidcClientId;
    @Value("${rag.model-vault.allowed-providers:qwen,siliconflow,deepseek,dashscope,zhipu,openai,volces}")
    private String allowedProvidersConfig;
    @Value("${rag.jwt.issuer:rag-admin}")
    private String jwtIssuer;
    @Value("${rag.jwt.audience:rag-engine}")
    private String jwtAudience;
    @Value("${rag.jwt.ttl-minutes:10}")
    private int jwtTtlMinutes;
    @Value("${rag.internal.service-id:rag-engine}")
    private String internalServiceId;
    @Value("${rag.internal.service-token:rag-engine-service-secret}")
    private String internalServiceToken;

    public AuthController(
            UserMappingService userMappingService, JwtEncoder jwtEncoder, RSAKey rsaKey,
            JWKSet publicJwkSet, Environment env, OAuth2AuthorizedClientManager authorizedClientManager,
            OidcUserService oidcUserService, RedisRevocationSync redisRevocationSync) {
        this.userMappingService = Objects.requireNonNull(userMappingService, "userMappingService 不能为空");
        this.jwtEncoder = Objects.requireNonNull(jwtEncoder, "jwtEncoder 不能为空");
        this.rsaKey = Objects.requireNonNull(rsaKey, "rsaKey 不能为空");
        this.publicJwkSet = Objects.requireNonNull(publicJwkSet, "publicJwkSet 不能为空");
        this.env = Objects.requireNonNull(env, "env 不能为空");
        this.authorizedClientManager = Objects.requireNonNull(authorizedClientManager, "authorizedClientManager 不能为空");
        this.oidcUserService = Objects.requireNonNull(oidcUserService, "oidcUserService 不能为空");
        this.redisRevocationSync = Objects.requireNonNull(redisRevocationSync, "redisRevocationSync 不能为空");
    }

    @GetMapping("/.well-known/jwks.json")
    public Map<String, Object> getJwks() {
        return publicJwkSet.toJSONObject();
    }

    private SessionLockEntry acquireSessionLock(String lockKey, boolean markLoggedOut) {
        SessionLockEntry entry = sessionRefreshLocks.compute(lockKey, (k, v) -> {
            SessionLockEntry e = (v != null) ? v : new SessionLockEntry();
            e.refs++;
            if (markLoggedOut) e.loggedOut = true;
            return e;
        });
        entry.lock.lock();
        return entry;
    }

    private void releaseSessionLock(String lockKey, SessionLockEntry entry) {
        try {
            if (entry.lock.isHeldByCurrentThread()) entry.lock.unlock();
        } finally {
            sessionRefreshLocks.computeIfPresent(lockKey, (k, v) -> (v == entry && --v.refs == 0) ? null : v);
        }
    }

    private UserCommitLockEntry retainUserEntry(String userKey) {
        return userCommitLocks.compute(userKey, (k, v) -> {
            UserCommitLockEntry e = (v != null) ? v : new UserCommitLockEntry();
            e.refs++;
            return e;
        });
    }

    private void releaseUserEntry(String userKey, UserCommitLockEntry entry) {
        userCommitLocks.computeIfPresent(userKey, (k, v) -> (v == entry && --v.refs == 0) ? null : v);
    }

    private UserCommitLockEntry acquireUserCommitLock(String userKey) {
        UserCommitLockEntry entry = retainUserEntry(userKey);
        entry.lock.lock();
        return entry;
    }

    private void releaseUserCommitLock(String userKey, UserCommitLockEntry entry) {
        try {
            if (entry.lock.isHeldByCurrentThread()) entry.lock.unlock();
        } finally {
            releaseUserEntry(userKey, entry);
        }
    }

    private static boolean isSessionStillValid(HttpServletRequest request, String expectedId) {
        if (request == null || expectedId == null) return false;
        HttpSession s = request.getSession(false);
        if (s == null || !expectedId.equals(s.getId())) return false;
        try {
            s.getCreationTime();
            return true;
        } catch (IllegalStateException e) {
            return false;
        }
    }

    private static String extractIdTokenFromSession(HttpServletRequest request, String expectedId) {
        if (!isSessionStillValid(request, expectedId)) return null;
        HttpSession session = request.getSession(false);
        if (session == null) return null;
        Object ctxObj = session.getAttribute(HttpSessionSecurityContextRepository.SPRING_SECURITY_CONTEXT_KEY);
        if (ctxObj instanceof SecurityContext sc
                && sc.getAuthentication() instanceof OAuth2AuthenticationToken latestToken
                && latestToken.getPrincipal() instanceof OidcUser latestOidcUser
                && latestOidcUser.getIdToken() != null) {
            return latestOidcUser.getIdToken().getTokenValue();
        }
        return null;
    }

    private long findExistingPermChangedMs(String tenantId, String externalId) {
        if (externalId == null || externalId.isBlank()) return 0L;
        return userMappingService.findExistingUserId(tenantId, externalId)
                .map(redisRevocationSync::getPermissionChangedAtMs).orElse(0L);
    }

    private long markPermissionChangedMonotonic(String userId) {
        long changedMs = Math.max(System.currentTimeMillis(), redisRevocationSync.getPermissionChangedAtMs(userId) + 1);
        redisRevocationSync.markPermissionChanged(userId, changedMs);
        return changedMs;
    }

    private void markExistingUserPermissionChanged(String tenantId, String externalId) {
        if (externalId == null || externalId.isBlank()) return;
        String userKey = tenantId + ":" + externalId;
        UserCommitLockEntry commitLock = acquireUserCommitLock(userKey);
        try {
            commitLock.revocationEpoch++;
            userMappingService.findExistingUserId(tenantId, externalId).ifPresent(this::markPermissionChangedMonotonic);
        } finally {
            releaseUserCommitLock(userKey, commitLock);
        }
    }

    private static boolean isTransientIdpError(Throwable ex, String errorCode) {
        if ("server_error".equalsIgnoreCase(errorCode) || "temporarily_unavailable".equalsIgnoreCase(errorCode)) {
            return true;
        }
        Throwable cursor = ex;
        for (int depth = 0; cursor != null && depth < 10; cursor = cursor.getCause(), depth++) {
            if (cursor instanceof IOException) return true;
            String msg = cursor.getMessage();
            if (msg != null) {
                String lower = msg.toLowerCase(Locale.ROOT);
                if (lower.contains("connection refused") || lower.contains("timed out") || lower.contains("timeout")
                        || lower.contains("502") || lower.contains("503") || lower.contains("504")) {
                    return true;
                }
            }
        }
        return false;
    }

    private void invalidateLocalSession(HttpServletRequest request, HttpServletResponse response) {
        if (request != null) {
            HttpSession session = request.getSession(false);
            if (session != null) {
                try {
                    session.invalidate();
                } catch (IllegalStateException ignored) {
                    // 会话已被并发失效或销毁
                }
            }
        }
        SecurityContextHolder.clearContext();
        if (response != null) {
            Cookie cookie = new Cookie("JSESSIONID", null);
            cookie.setPath("/");
            cookie.setMaxAge(0);
            cookie.setHttpOnly(true);
            response.addCookie(cookie);
        }
    }

    /**
     * 会话换短期 cv=1 极简身份 JWT（仅含身份与双版本号，权限统一由 Python 端按 PostgreSQL 实时解析）
     */
    @PostMapping("/api/admin/auth/token")
    public Map<String, Object> exchangeToken(
            @AuthenticationPrincipal OidcUser oidcUser, Authentication authentication,
            HttpServletRequest request, HttpServletResponse response) {
        if (oidcUser == null || !(authentication instanceof OAuth2AuthenticationToken oauthToken)
                || request == null || response == null) {
            invalidateLocalSession(request, response);
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【鉴权失败】缺少 OIDC 会话身份");
        }
        HttpSession initSession = request.getSession(false);
        if (initSession == null || !isSessionStillValid(request, initSession.getId())) {
            invalidateLocalSession(request, response);
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【会话失效】本地会话已销毁或过期，请重新登录");
        }

        String lockKey = initSession.getId();
        SessionLockEntry lockEntry = acquireSessionLock(lockKey, false);
        try {
            if (lockEntry.loggedOut || !isSessionStillValid(request, lockKey)) {
                invalidateLocalSession(request, response);
                throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【会话失效】本地会话已销毁或过期，请重新登录");
            }
            OidcUser effectiveOidcUser = oidcUser;
            OAuth2AuthenticationToken effectiveOauthToken = oauthToken;
            HttpSession activeSession = request.getSession(false);
            if (activeSession != null
                    && activeSession.getAttribute(HttpSessionSecurityContextRepository.SPRING_SECURITY_CONTEXT_KEY) instanceof SecurityContext sc
                    && sc.getAuthentication() instanceof OAuth2AuthenticationToken latestToken
                    && latestToken.getPrincipal() instanceof OidcUser latestOidcUser) {
                effectiveOauthToken = latestToken;
                effectiveOidcUser = latestOidcUser;
            }

            String preTenant = UserMappingService.extractTenantId(effectiveOidcUser);
            String preSub = effectiveOidcUser.getSubject();
            String userKey = preTenant + ":" + preSub;
            UserCommitLockEntry preUserEntry = retainUserEntry(userKey);
            try {
                // 远端 IdP IO 期间仅持有引用计数防回收，不长期持有用户提交锁
                long reqOrder;
                long revokeBefore;
                preUserEntry.lock.lock();
                try {
                    reqOrder = ++preUserEntry.nextOrder;
                    revokeBefore = preUserEntry.revocationEpoch;
                } finally {
                    preUserEntry.lock.unlock();
                }
                long permMsBefore = findExistingPermChangedMs(preTenant, preSub);
                Set<String> previousIdpDepts = new LinkedHashSet<>(UserMappingService.extractDeptPaths(effectiveOidcUser));
                String previousPosition = UserMappingService.extractPositionCode(effectiveOidcUser);

                OidcUser refreshedUser;
                try {
                    OAuth2AuthorizeRequest authorizeRequest = OAuth2AuthorizeRequest
                            .withClientRegistrationId(effectiveOauthToken.getAuthorizedClientRegistrationId())
                            .principal(effectiveOauthToken)
                            .attribute(HttpServletRequest.class.getName(), request)
                            .attribute(HttpServletResponse.class.getName(), response)
                            .build();
                    OAuth2AuthorizedClient authorizedClient = authorizedClientManager.authorize(authorizeRequest);
                    if (authorizedClient == null || authorizedClient.getAccessToken() == null) {
                        markExistingUserPermissionChanged(preTenant, preSub);
                        invalidateLocalSession(request, response);
                        throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【会话失效】企业 IdP 授权已过期或被撤销，请重新登录");
                    }
                    refreshedUser = oidcUserService.loadUser(new OidcUserRequest(
                            authorizedClient.getClientRegistration(), authorizedClient.getAccessToken(), effectiveOidcUser.getIdToken()));
                    if (refreshedUser == null) {
                        markExistingUserPermissionChanged(preTenant, preSub);
                        invalidateLocalSession(request, response);
                        throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【会话失效】企业 IdP 未返回有效身份声明，请重新登录");
                    }
                } catch (ResponseStatusException e) {
                    throw e;
                } catch (OAuth2AuthorizationException | OAuth2AuthenticationException ex) {
                    String errorCode = (ex instanceof OAuth2AuthorizationException authzEx)
                            ? authzEx.getError().getErrorCode()
                            : ((OAuth2AuthenticationException) ex).getError().getErrorCode();
                    if (isTransientIdpError(ex, errorCode)) {
                        log.warn("[OIDC_SESSION_REFRESH] IdP 临时通信或服务异常 (code={})，Fail-Fast 拒绝本次换票但不写入全账号封禁: {}",
                                errorCode, ex.getMessage());
                        throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "【鉴权中台暂时不可用】企业 IdP 通信异常，请稍后重试", ex);
                    }
                    log.warn("[OIDC_SESSION_REFRESH] IdP 明确拒绝或撤销当前会话 (code={})，主动销毁本地会话并淘汰当前用户既有权限票据: {}",
                            errorCode, ex.getMessage());
                    markExistingUserPermissionChanged(preTenant, preSub);
                    invalidateLocalSession(request, response);
                    throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【会话失效】企业身份授权已过期或被撤销，请重新登录", ex);
                } catch (Exception ex) {
                    if (isTransientIdpError(ex, null)) {
                        log.warn("[OIDC_SESSION_REFRESH] IdP 临时网络或服务端异常，Fail-Fast 拒绝本次换票但不封禁账号: {}", ex.getMessage());
                        throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "【鉴权中台暂时不可用】企业 IdP 通信异常，请稍后重试", ex);
                    }
                    log.warn("[OIDC_SESSION_REFRESH] IdP 实时刷新身份失败，主动销毁本地会话: {}", ex.getMessage());
                    markExistingUserPermissionChanged(preTenant, preSub);
                    invalidateLocalSession(request, response);
                    throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【会话失效】企业身份状态已变更或停用，请重新登录", ex);
                }

                String finalTenant = UserMappingService.extractTenantId(refreshedUser);
                String finalSub = refreshedUser.getSubject();
                if (!Objects.equals(preTenant, finalTenant) || !Objects.equals(preSub, finalSub)) {
                    log.warn("[OIDC_SESSION_REFRESH] 刷新前后租户或主体发生变更 (tenant_changed={}, subject_changed={})，拒绝在线跨身份换票并销毁会话",
                            !Objects.equals(preTenant, finalTenant), !Objects.equals(preSub, finalSub));
                    markExistingUserPermissionChanged(preTenant, preSub);
                    invalidateLocalSession(request, response);
                    throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【会话失效】企业身份租户或主体已变更，请重新登录");
                }
                preUserEntry.lock.lock();
                try {
                    if (lockEntry.loggedOut || !isSessionStillValid(request, lockKey)) {
                        invalidateLocalSession(request, response);
                        throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【会话失效】本地会话在刷新期间已登出或失效，请重新登录");
                    }
                    long permMsNow = findExistingPermChangedMs(preTenant, preSub);
                    if (preUserEntry.revocationEpoch != revokeBefore
                            || reqOrder <= preUserEntry.lastCommittedOrder
                            || permMsNow > permMsBefore) {
                        throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【并发状态变更】已有更新的身份刷新或权限变更提交，请重试");
                    }

                    MappedIdentity mapped;
                    try {
                        mapped = userMappingService.mapAndProvision(refreshedUser);
                    } catch (ResponseStatusException e) {
                        if (e.getStatusCode().value() != HttpStatus.SERVICE_UNAVAILABLE.value()) {
                            preUserEntry.revocationEpoch++;
                        }
                        throw e;
                    }

                    SecurityContext context = SecurityContextHolder.createEmptyContext();
                    context.setAuthentication(new OAuth2AuthenticationToken(
                            refreshedUser, refreshedUser.getAuthorities(), effectiveOauthToken.getAuthorizedClientRegistrationId()));
                    SecurityContextHolder.setContext(context);
                    HttpSession session = request.getSession(false);
                    if (session != null) {
                        session.setAttribute(HttpSessionSecurityContextRepository.SPRING_SECURITY_CONTEXT_KEY, context);
                    }

                    boolean deptsChanged = !Objects.equals(previousIdpDepts, new LinkedHashSet<>(UserMappingService.extractDeptPaths(refreshedUser)));
                    boolean positionChanged = !Objects.equals(previousPosition, UserMappingService.extractPositionCode(refreshedUser));
                    Instant now = Instant.now();
                    String userIdStr = mapped.user().id().toString();
                    preUserEntry.lastCommittedOrder = Math.max(preUserEntry.lastCommittedOrder, reqOrder);
                    long permChangedMs;
                    if (deptsChanged || positionChanged || mapped.idpDepartmentsMutated() || mapped.positionMutated()) {
                        preUserEntry.revocationEpoch++;
                        permChangedMs = markPermissionChangedMonotonic(userIdStr);
                    } else {
                        permChangedMs = redisRevocationSync.getPermissionChangedAtMs(userIdStr);
                    }
                    long issuedAtMs = Math.max(System.currentTimeMillis(), permChangedMs + 1);
                    JwtClaimsSet claims = JwtClaimsSet.builder()
                            .issuer(jwtIssuer).audience(List.of(jwtAudience)).subject(userIdStr)
                            .claim("username", mapped.user().realName()).claim("tenant_id", mapped.user().tenantId())
                            .claim("authz_ver", mapped.user().authzVersion()).claim("policy_epoch", mapped.policyEpoch())
                            .claim("is_to_c", false).claim("cv", 1).claim("typ", "access").claim("iat_ms", issuedAtMs)
                            .issuedAt(now).expiresAt(now.plus(jwtTtlMinutes, ChronoUnit.MINUTES))
                            .build();
                    String token = jwtEncoder.encode(JwtEncoderParameters.from(
                            JwsHeader.with(SignatureAlgorithm.RS256).keyId(rsaKey.getKeyID()).build(), claims)).getTokenValue();
                    Map<String, Object> resp = new LinkedHashMap<>();
                    resp.put("access_token", token);
                    resp.put("token_type", "bearer");
                    resp.put("expires_in", jwtTtlMinutes * 60L);
                    return resp;
                } finally {
                    if (preUserEntry.lock.isHeldByCurrentThread()) {
                        preUserEntry.lock.unlock();
                    }
                }
            } finally {
                releaseUserEntry(userKey, preUserEntry);
            }
        } finally {
            releaseSessionLock(lockKey, lockEntry);
        }
    }

    private static String resolveClientOrigin(HttpServletRequest request) {
        String origin = request != null ? request.getHeader("Origin") : null;
        if (origin != null && (origin.startsWith("http://") || origin.startsWith("https://"))) {
            return origin.endsWith("/") ? origin.substring(0, origin.length() - 1) : origin;
        }
        String proto = request != null ? request.getHeader("X-Forwarded-Proto") : null;
        String host = request != null ? request.getHeader("X-Forwarded-Host") : null;
        if (proto != null && !proto.isBlank() && host != null && !host.isBlank()) {
            return proto.split(",")[0].trim() + "://" + host.split(",")[0].trim();
        }
        if (request == null) {
            return "http://localhost:5173";
        }
        String scheme = request.getScheme();
        int port = request.getServerPort();
        boolean isDefault = ("http".equalsIgnoreCase(scheme) && port == 80) || ("https".equalsIgnoreCase(scheme) && port == 443);
        return scheme + "://" + request.getServerName() + (isDefault ? "" : ":" + port);
    }

    @PostMapping("/api/admin/auth/logout")
    public Map<String, Object> logout(
            @AuthenticationPrincipal OidcUser oidcUser, Authentication authentication,
            HttpServletRequest request, HttpServletResponse response) {
        if (oidcEndSessionUri == null || oidcEndSessionUri.isBlank()) {
            throw new ResponseStatusException(HttpStatus.INTERNAL_SERVER_ERROR, "【鉴权配置错误】缺少 rag.oidc.end-session-uri");
        }
        OidcUser effectiveUser = oidcUser != null
                ? oidcUser
                : (authentication != null && authentication.getPrincipal() instanceof OidcUser u ? u : null);
        String idToken = (effectiveUser != null && effectiveUser.getIdToken() != null)
                ? effectiveUser.getIdToken().getTokenValue()
                : null;

        HttpSession cur = request != null ? request.getSession(false) : null;
        if (cur != null) {
            String lockKey = cur.getId();
            SessionLockEntry lockEntry = acquireSessionLock(lockKey, true);
            try {
                if (idToken == null || idToken.isBlank()) {
                    idToken = extractIdTokenFromSession(request, lockKey);
                }
                invalidateLocalSession(request, response);
            } finally {
                releaseSessionLock(lockKey, lockEntry);
            }
        } else {
            invalidateLocalSession(request, response);
        }

        String postLogoutRedirectUri = resolveClientOrigin(request) + "/oauth2/authorization/corp-sso";
        UriComponentsBuilder builder = UriComponentsBuilder.fromUriString(oidcEndSessionUri.trim())
                .queryParam("post_logout_redirect_uri", postLogoutRedirectUri);
        if (idToken != null && !idToken.isBlank()) {
            builder.queryParam("id_token_hint", idToken);
        } else {
            builder.queryParam("client_id", oidcClientId);
        }
        String logoutUrl = builder.build().encode().toUriString();
        return Map.of("code", 200, "message", "Logged out successfully", "logout_url", logoutUrl);
    }

    public record ModelTokenRequest(String provider, List<String> scopes) {}

    @PostMapping("/api/admin/internal/model-token")
    public Map<String, Object> issueModelToken(
            @RequestHeader(value = "X-Service-Id", required = false) String serviceId,
            @RequestHeader(value = "X-Service-Token", required = false) String serviceToken,
            @RequestBody ModelTokenRequest req) {
        if (serviceId == null || serviceToken == null
                || !internalServiceId.equals(serviceId) || !internalServiceToken.equals(serviceToken)) {
            log.warn("[MODEL_KEY_AUDIT] status=DENIED reason=INVALID_SERVICE_TOKEN service_id={}", serviceId);
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【安全拒绝】服务身份校验失败 (Invalid Service Token)");
        }

        String provider = req != null && req.provider() != null ? req.provider().toLowerCase().trim() : "";
        String cfg = allowedProvidersConfig != null ? allowedProvidersConfig : "qwen,siliconflow,deepseek,dashscope,zhipu,openai,volces";
        Set<String> allowedProviders = Arrays.stream(cfg.split(","))
                .map(String::trim).map(String::toLowerCase).filter(s -> !s.isEmpty()).collect(Collectors.toSet());
        if (!allowedProviders.contains(provider)) {
            log.warn("[MODEL_KEY_AUDIT] status=DENIED reason=UNSUPPORTED_PROVIDER service_id={} provider={}", serviceId, provider);
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【安全拒绝】未知或未授权的模型供应商: " + provider);
        }
        if (req.scopes() == null || req.scopes().isEmpty()) {
            log.warn("[MODEL_KEY_AUDIT] status=DENIED reason=EMPTY_SCOPES service_id={} provider={}", serviceId, provider);
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【安全拒绝】未声明模型调用 scopes");
        }
        for (String scope : req.scopes()) {
            if (!ALLOWED_SCOPES.contains(scope)) {
                log.warn("[MODEL_KEY_AUDIT] status=DENIED reason=UNAUTHORIZED_SCOPE service_id={} provider={} scope={}", serviceId, provider, scope);
                throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【安全拒绝】未授权的调用 scope: " + scope);
            }
        }

        String baseUrl = env.getProperty("rag.model-vault." + provider + ".base-url");
        String apiKey = env.getProperty("rag.model-vault." + provider + ".api-key");
        if (baseUrl == null || baseUrl.isBlank() || apiKey == null || apiKey.isBlank()) {
            log.error("[MODEL_KEY_AUDIT] status=ERROR reason=VAULT_KEY_MISSING service_id={} provider={}", serviceId, provider);
            throw new ResponseStatusException(HttpStatus.INTERNAL_SERVER_ERROR, "【鉴权中台错误】Vault 中未配置供应商 [" + provider + "] 密钥");
        }

        long nowSec = Instant.now().getEpochSecond();
        long expSec = nowSec + 600;
        String masked = apiKey.length() > 8
                ? apiKey.substring(0, 4) + "****" + apiKey.substring(apiKey.length() - 4)
                : "sk-****";
        log.info("[MODEL_KEY_AUDIT] status=ISSUED service_id={} provider={} scopes={} masked={} issued_at={} expires_at={}",
                serviceId, provider, req.scopes(), masked, nowSec, expSec);

        Map<String, Object> resp = new LinkedHashMap<>();
        resp.put("provider", provider);
        resp.put("base_url", baseUrl.trim());
        resp.put("api_key", apiKey.trim());
        resp.put("expires_at", expSec);
        resp.put("masked", masked);
        return resp;
    }
}
