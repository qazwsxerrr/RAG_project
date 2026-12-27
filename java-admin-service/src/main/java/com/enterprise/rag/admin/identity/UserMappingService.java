package com.enterprise.rag.admin.identity;

import com.enterprise.rag.admin.mapper.IdentityMapper;
import com.enterprise.rag.admin.mapper.IdentityMapper.UserRecord;
import org.springframework.http.HttpStatus;
import org.springframework.security.oauth2.core.oidc.OidcUserInfo;
import org.springframework.security.oauth2.core.oidc.user.OidcUser;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.server.ResponseStatusException;

import java.util.*;

/**
 * 外部企业 IdP 组织身份同步服务：
 * 仅负责将 Keycloak 下发的可信用户、部门与职级同步到 PostgreSQL，不重复解析业务权限，也不隐式篡改角色分配表。
 */
@Service
public class UserMappingService {

    private final IdentityMapper identityMapper;
    private final RedisRevocationSync redisRevocationSync;

    public UserMappingService(IdentityMapper identityMapper, RedisRevocationSync redisRevocationSync) {
        this.identityMapper = Objects.requireNonNull(identityMapper, "identityMapper 不能为空");
        this.redisRevocationSync = Objects.requireNonNull(redisRevocationSync, "redisRevocationSync 不能为空");
    }

    public record MappedIdentity(
            UserRecord user,
            long policyEpoch,
            boolean idpDepartmentsMutated,
            boolean positionMutated
    ) {}

    @Transactional(noRollbackFor = ResponseStatusException.class)
    public MappedIdentity mapAndProvision(OidcUser oidcUser) {
        if (oidcUser == null) {
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【鉴权失败】缺少 OIDC 会话身份");
        }
        String externalId = oidcUser.getSubject();
        if (externalId == null || externalId.isBlank()) {
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "【鉴权失败】OIDC id_token 缺少 sub Claim");
        }

        String tenantId = extractTenantId(oidcUser);
        String realName = firstNonBlank(
                readStringClaim(oidcUser, "preferred_username"),
                readStringClaim(oidcUser, "name"),
                oidcUser.getUserInfo() == null ? oidcUser.getName() : null,
                "employee_" + externalId.substring(0, Math.min(8, externalId.length()))
        );

        String positionCode = extractPositionCode(oidcUser);
        if (positionCode == null || positionCode.isBlank()) {
            revokeExistingUserIfPresent(tenantId, externalId);
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【拒绝建档】企业 IdP 未下发有效职级 position_code");
        }
        try {
            identityMapper.validatePositionClearance(tenantId, positionCode);
        } catch (ResponseStatusException ex) {
            revokeExistingUserIfPresent(tenantId, externalId);
            throw ex;
        }

        List<String> belongingPaths = extractBelongingDeptPaths(oidcUser);
        boolean hasRootDeptMarker = belongingPaths.contains("/");
        List<String> concreteIdpDepts = new ArrayList<>(
                belongingPaths.stream().filter(p -> p != null && !p.isBlank() && !"/".equals(p)).toList()
        );

        String explicitPrimary;
        try {
            explicitPrimary = extractExplicitPrimaryDeptPath(oidcUser);
        } catch (ResponseStatusException ex) {
            revokeExistingUserIfPresent(tenantId, externalId);
            throw ex;
        }
        if ("/".equals(explicitPrimary)) {
            if (!concreteIdpDepts.isEmpty()) {
                revokeExistingUserIfPresent(tenantId, externalId);
                throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【拒绝建档】IdP 主部门属性 dept_path 不能为根路径 /");
            }
            hasRootDeptMarker = true;
            explicitPrimary = "";
        }

        if (!concreteIdpDepts.isEmpty() && !explicitPrimary.isBlank() && !concreteIdpDepts.contains(explicitPrimary)) {
            revokeExistingUserIfPresent(tenantId, externalId);
            throw new ResponseStatusException(
                    HttpStatus.FORBIDDEN,
                    "【拒绝建档】IdP 主部门 dept_path [" + explicitPrimary + "] 不在员工所属部门集合 " + concreteIdpDepts + " 中"
            );
        }
        if (concreteIdpDepts.isEmpty() && !hasRootDeptMarker && !explicitPrimary.isBlank()) {
            concreteIdpDepts.add(explicitPrimary);
        }
        if (concreteIdpDepts.isEmpty() && !hasRootDeptMarker) {
            revokeExistingUserIfPresent(tenantId, externalId);
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【拒绝建档】企业 IdP 未下发有效部门路径 (dept_paths/dept_path/groups)");
        }

        String desiredPrimaryDeptPath = concreteIdpDepts.size() == 1
                ? concreteIdpDepts.getFirst()
                : (!explicitPrimary.isBlank() ? explicitPrimary : "");

        Optional<UserRecord> existingBefore = identityMapper.findUser(tenantId, "oidc:corp-sso", externalId);
        UserRecord user = identityMapper.upsertUser(tenantId, "oidc:corp-sso", externalId, realName, positionCode);
        boolean positionMutated = existingBefore.isPresent()
                && !Objects.equals(existingBefore.get().positionCode(), user.positionCode());

        if (!user.isActive()) {
            redisRevocationSync.markUserRevoked(user.id().toString());
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【拒绝签发】该员工账号已被停用，禁止签发业务令牌");
        }

        boolean idpDeptsMutated = identityMapper.syncIdpUserDepartments(
                tenantId, user.id(), concreteIdpDepts, desiredPrimaryDeptPath
        );
        if (idpDeptsMutated) {
            identityMapper.incrementUserAuthzVersion(tenantId, user.id());
            user = identityMapper.findUserById(tenantId, user.id()).orElse(user);
        }

        long policyEpoch = identityMapper.getTenantPolicyEpoch(tenantId);
        redisRevocationSync.clearUserRevoked(user.id().toString());

        return new MappedIdentity(user, policyEpoch, idpDeptsMutated, positionMutated);
    }

    public void revokeExistingUserIfPresent(String tenantId, String externalId) {
        if (externalId == null || externalId.isBlank()) return;
        String safeTenant = (tenantId == null || tenantId.isBlank()) ? IdentityMapper.DEFAULT_TENANT_ID : tenantId.trim();
        identityMapper.findUser(safeTenant, "oidc:corp-sso", externalId.trim())
                .ifPresent(u -> redisRevocationSync.markUserRevoked(u.id().toString()));
    }

    public Optional<String> findExistingUserId(String tenantId, String externalId) {
        if (externalId == null || externalId.isBlank()) return Optional.empty();
        String safeTenant = (tenantId == null || tenantId.isBlank()) ? IdentityMapper.DEFAULT_TENANT_ID : tenantId.trim();
        return identityMapper.findUser(safeTenant, "oidc:corp-sso", externalId.trim()).map(u -> u.id().toString());
    }

    public static List<String> extractDeptPaths(OidcUser oidcUser) {
        if (oidcUser == null) return Collections.emptyList();
        Set<String> paths = new LinkedHashSet<>(extractBelongingDeptPaths(oidcUser));
        Object rawSingle = readFreshClaim(oidcUser, "dept_path");
        if (rawSingle instanceof Collection<?> col) {
            for (Object item : col) {
                if (item != null) {
                    String norm = IdentityMapper.normalizeDeptPath(String.valueOf(item));
                    if (norm != null) paths.add(norm);
                }
            }
        } else if (rawSingle != null) {
            String normSingle = IdentityMapper.normalizeDeptPath(String.valueOf(rawSingle));
            if (normSingle != null) paths.add(normSingle);
        }
        return List.copyOf(paths);
    }

    public static List<String> extractBelongingDeptPaths(OidcUser oidcUser) {
        if (oidcUser == null) return Collections.emptyList();
        Set<String> paths = new LinkedHashSet<>();
        for (String item : readStringListClaim(oidcUser, "dept_paths")) {
            String norm = IdentityMapper.normalizeDeptPath(item);
            if (norm != null) paths.add(norm);
        }
        for (String g : readStringListClaim(oidcUser, "groups")) {
            if (g != null && g.startsWith("/corp/")) {
                String mapped = IdentityMapper.normalizeDeptPath(g.substring("/corp".length()));
                if (mapped != null) paths.add(mapped);
            }
        }
        return List.copyOf(paths);
    }

    public static String extractExplicitPrimaryDeptPath(OidcUser oidcUser) {
        if (oidcUser == null) return "";
        Object raw = readFreshClaim(oidcUser, "dept_path");
        if (raw == null) return "";
        if (raw instanceof Collection<?> col) {
            Set<String> distinct = new LinkedHashSet<>();
            for (Object item : col) {
                if (item == null) continue;
                String trimmed = String.valueOf(item).trim();
                if (trimmed.isEmpty()) continue;
                String norm = IdentityMapper.normalizeDeptPath(trimmed);
                if (norm == null) {
                    throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【拒绝建档】IdP 主部门属性 dept_path 格式非法: " + trimmed);
                }
                distinct.add(norm);
            }
            if (distinct.size() > 1) {
                throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【拒绝建档】IdP 主部门属性 dept_path 存在多值冲突: " + distinct);
            }
            return distinct.isEmpty() ? "" : distinct.iterator().next();
        }
        String trimmed = String.valueOf(raw).trim();
        if (trimmed.isEmpty()) return "";
        String norm = IdentityMapper.normalizeDeptPath(trimmed);
        if (norm == null) {
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【拒绝建档】IdP 主部门属性 dept_path 格式非法: " + trimmed);
        }
        return norm;
    }

    public static String extractPositionCode(OidcUser oidcUser) {
        String pos = oidcUser == null ? null : readStringClaim(oidcUser, "position_code");
        return (pos == null || pos.isBlank()) ? null : pos.trim().toUpperCase(Locale.ROOT);
    }

    public static String extractTenantId(OidcUser oidcUser) {
        String tid = oidcUser == null ? null : readStringClaim(oidcUser, "tenant_id");
        return (tid == null || tid.isBlank()) ? IdentityMapper.DEFAULT_TENANT_ID : tid.trim();
    }

    private static String firstNonBlank(String... candidates) {
        for (String c : candidates) {
            if (c != null && !c.isBlank()) return c;
        }
        return "employee";
    }

    private static Object readFreshClaim(OidcUser oidcUser, String claimName) {
        OidcUserInfo userInfo = oidcUser.getUserInfo();
        return userInfo != null ? userInfo.getClaim(claimName) : oidcUser.getAttribute(claimName);
    }

    private static String readStringClaim(OidcUser oidcUser, String claimName) {
        Object val = readFreshClaim(oidcUser, claimName);
        return val != null ? String.valueOf(val) : null;
    }

    private static List<String> readStringListClaim(OidcUser oidcUser, String claimName) {
        Object raw = readFreshClaim(oidcUser, claimName);
        if (raw instanceof Collection<?> col) {
            List<String> list = new ArrayList<>(col.size());
            for (Object item : col) {
                if (item != null) list.add(String.valueOf(item));
            }
            return list;
        }
        return Collections.emptyList();
    }
}
