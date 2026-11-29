package com.enterprise.rag.admin.mapper;

import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.stereotype.Repository;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.server.ResponseStatusException;

import java.sql.Timestamp;
import java.time.Duration;
import java.time.Instant;
import java.util.*;

/**
 * 外部企业 IdP 身份同步仓储（用户、部门、职级校验与策略纪元）。
 * 权限策略与角色分配判定统一由 Python 端负责，本类不再查询角色/分配表。
 */
@Repository
public class IdentityMapper {

    public static final String DEFAULT_TENANT_ID = "default_tenant";

    private final JdbcTemplate jdbcTemplate;

    public IdentityMapper(JdbcTemplate jdbcTemplate) {
        this.jdbcTemplate = jdbcTemplate;
    }

    public record UserRecord(
            UUID id, String tenantId, String externalId, String idSource, String realName,
            boolean isActive, String positionCode, long authzVersion, Instant lastLoginAt, Instant createdAt
    ) {}

    public record DepartmentRecord(
            UUID id, String tenantId, UUID parentId, String name, String path,
            int sortOrder, String status, Instant createdAt
    ) {}

    public record PositionRecord(
            String tenantId, String positionCode, String positionName, int rankOrder,
            int defaultClearanceLevel, int minClearance, int maxClearance, boolean isLocked,
            String description, Instant updatedAt
    ) {}

    public record UserDepartmentRecord(
            UUID id, String tenantId, UUID userId, UUID departmentId, String deptPath,
            boolean isPrimary, Instant createdAt
    ) {}

    private static Instant toInstant(Timestamp ts) {
        return ts != null ? ts.toInstant() : null;
    }

    private final RowMapper<UserRecord> userRowMapper = (rs, i) -> new UserRecord(
            (UUID) rs.getObject("id"), rs.getString("tenant_id"), rs.getString("external_id"),
            rs.getString("id_source"), rs.getString("real_name"), rs.getBoolean("is_active"),
            rs.getString("position_code"), rs.getLong("authz_version"),
            toInstant(rs.getTimestamp("last_login_at")), toInstant(rs.getTimestamp("created_at")));

    private final RowMapper<DepartmentRecord> deptRowMapper = (rs, i) -> new DepartmentRecord(
            (UUID) rs.getObject("id"), rs.getString("tenant_id"), (UUID) rs.getObject("parent_id"),
            rs.getString("name"), rs.getString("path"), rs.getInt("sort_order"),
            rs.getString("status"), toInstant(rs.getTimestamp("created_at")));

    private final RowMapper<PositionRecord> positionRowMapper = (rs, i) -> new PositionRecord(
            rs.getString("tenant_id"), rs.getString("position_code"), rs.getString("position_name"),
            rs.getInt("rank_order"), rs.getInt("default_clearance_level"),
            rs.getInt("min_clearance"), rs.getInt("max_clearance"), rs.getBoolean("is_locked"),
            rs.getString("description"), toInstant(rs.getTimestamp("updated_at")));

    private final RowMapper<UserDepartmentRecord> userDeptRowMapper = (rs, i) -> new UserDepartmentRecord(
            (UUID) rs.getObject("id"), rs.getString("tenant_id"), (UUID) rs.getObject("user_id"),
            (UUID) rs.getObject("department_id"), rs.getString("dept_path"),
            rs.getBoolean("is_primary"), toInstant(rs.getTimestamp("created_at")));

    private static final String USER_SELECT =
            "SELECT id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, last_login_at, created_at FROM sys_users ";

    public Optional<UserRecord> findUser(String tenantId, String idSource, String externalId) {
        return jdbcTemplate.query(USER_SELECT + "WHERE tenant_id = ? AND id_source = ? AND external_id = ?", userRowMapper, tenantId, idSource, externalId).stream().findFirst();
    }

    public Optional<UserRecord> findUserById(String tenantId, UUID userId) {
        return jdbcTemplate.query(USER_SELECT + "WHERE tenant_id = ? AND id = ?", userRowMapper, tenantId, userId).stream().findFirst();
    }

    public Optional<UserRecord> findUserByRealName(String tenantId, String idSource, String realName) {
        if (realName == null || realName.isBlank()) return Optional.empty();
        return jdbcTemplate.query(
                USER_SELECT + "WHERE tenant_id = ? AND id_source = ? AND LOWER(real_name) = LOWER(?) ORDER BY last_login_at DESC NULLS LAST, created_at DESC LIMIT 1",
                userRowMapper, tenantId, idSource, realName.trim()
        ).stream().findFirst();
    }

    public Optional<PositionRecord> findPosition(String tenantId, String positionCode) {
        return jdbcTemplate.query(
                "SELECT tenant_id, position_code, position_name, rank_order, default_clearance_level, " +
                "min_clearance, max_clearance, is_locked, description, updated_at " +
                "FROM sys_positions WHERE tenant_id = ? AND position_code = ?",
                positionRowMapper, tenantId, positionCode
        ).stream().findFirst();
    }

    public int validatePositionClearance(String tenantId, String positionCode) {
        String code = positionCode == null ? "" : positionCode.trim().toUpperCase(Locale.ROOT);
        PositionRecord pos = findPosition(tenantId, code).orElseThrow(() ->
                new ResponseStatusException(HttpStatus.FORBIDDEN, "【拒绝签发】职级 [" + code + "] 未在 sys_positions 注册"));
        int defLvl = pos.defaultClearanceLevel();
        if ("INTERN_EXT".equals(code) && (defLvl != 1 || pos.minClearance() != 1 || pos.maxClearance() != 1 || !pos.isLocked())) {
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【安全拦截】实习生职级 (INTERN_EXT) 密级配置异常，必须锁定 L1");
        }
        if (defLvl < pos.minClearance() || defLvl > pos.maxClearance()) {
            throw new ResponseStatusException(
                    HttpStatus.FORBIDDEN,
                    "【安全拦截】职级 [" + code + "] 默认密级 L" + defLvl + " 超出安全上限区间 [L" + pos.minClearance() + ", L" + pos.maxClearance() + "]");
        }
        return defLvl;
    }

    public UserRecord upsertUser(String tenantId, String idSource, String externalId, String realName, String positionCode) {
        String safeTenant = (tenantId == null || tenantId.isBlank()) ? DEFAULT_TENANT_ID : tenantId.trim();
        if (positionCode == null || positionCode.isBlank()) {
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "【拒绝签发】企业 IdP 未下发有效职级 position_code");
        }
        String validIdpPosition = positionCode.trim().toUpperCase(Locale.ROOT);
        validatePositionClearance(safeTenant, validIdpPosition);

        Optional<UserRecord> existing = findUser(safeTenant, idSource, externalId);
        if (existing.isPresent()) {
            UserRecord u = existing.get();
            boolean nameChanged = !Objects.equals(u.realName(), realName);
            boolean positionChanged = !Objects.equals(u.positionCode(), validIdpPosition);
            boolean lastLoginStale = u.lastLoginAt() == null || Duration.between(u.lastLoginAt(), Instant.now()).compareTo(Duration.ofMinutes(5)) >= 0;
            if (!nameChanged && !positionChanged && !lastLoginStale) return u;
            jdbcTemplate.update(
                    "UPDATE sys_users SET real_name = ?, position_code = ?, authz_version = authz_version + ?, last_login_at = NOW() WHERE tenant_id = ? AND id = ?",
                    realName, validIdpPosition, positionChanged ? 1 : 0, safeTenant, u.id());
            return findUserById(safeTenant, u.id()).orElse(u);
        }

        Optional<UserRecord> sameName = findUserByRealName(safeTenant, idSource, realName);
        if (sameName.isPresent()) {
            UserRecord u = sameName.get();
            boolean positionChanged = !Objects.equals(u.positionCode(), validIdpPosition);
            jdbcTemplate.update(
                    "UPDATE sys_users SET external_id = ?, real_name = ?, position_code = ?, authz_version = authz_version + ?, last_login_at = NOW() WHERE tenant_id = ? AND id = ?",
                    externalId, realName, validIdpPosition, positionChanged ? 1 : 0, safeTenant, u.id());
            return findUserById(safeTenant, u.id()).orElse(u);
        }

        UUID newId = UUID.randomUUID();
        int inserted = jdbcTemplate.update(
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, last_login_at, created_at) " +
                "VALUES (?, ?, ?, ?, ?, TRUE, ?, 1, NOW(), NOW()) ON CONFLICT (tenant_id, id_source, external_id) DO NOTHING",
                newId, safeTenant, externalId, idSource, realName, validIdpPosition);
        if (inserted > 0) return findUserById(safeTenant, newId).orElseThrow();
        return findUser(safeTenant, idSource, externalId).orElseThrow(() -> new IllegalStateException("用户并发建档后读取失败: " + externalId));
    }

    public long incrementUserAuthzVersion(String tenantId, UUID userId) {
        Long ver = jdbcTemplate.queryForObject(
                "UPDATE sys_users SET authz_version = authz_version + 1 WHERE tenant_id = ? AND id = ? RETURNING authz_version",
                Long.class, tenantId, userId);
        if (ver == null) throw new IllegalStateException("递增用户 authz_version 失败，用户不存在: " + userId);
        return ver;
    }

    public long getTenantPolicyEpoch(String tenantId) {
        String safeTenant = (tenantId == null || tenantId.isBlank()) ? DEFAULT_TENANT_ID : tenantId.trim();
        List<Long> rows = jdbcTemplate.query("SELECT policy_epoch FROM sys_tenant_policy_epochs WHERE tenant_id = ?", (rs, i) -> rs.getLong("policy_epoch"), safeTenant);
        if (!rows.isEmpty()) return rows.getFirst();
        jdbcTemplate.update("INSERT INTO sys_tenant_policy_epochs (tenant_id, policy_epoch, updated_at) VALUES (?, 1, NOW()) ON CONFLICT (tenant_id) DO NOTHING", safeTenant);
        return jdbcTemplate.queryForObject("SELECT policy_epoch FROM sys_tenant_policy_epochs WHERE tenant_id = ?", Long.class, safeTenant);
    }

    public DepartmentRecord ensureDepartmentPath(String tenantId, String rawPath) {
        String normalized = normalizeDeptPath(rawPath);
        if (normalized == null || "/".equals(normalized)) throw new IllegalArgumentException("非法部门路径: " + rawPath);
        Optional<DepartmentRecord> direct = findDepartmentByPath(tenantId, normalized);
        if (direct.isPresent()) return direct.get();

        UUID parentId = null;
        StringBuilder pathBuilder = new StringBuilder();
        DepartmentRecord current = null;
        for (String seg : normalized.substring(1).split("/")) {
            if (seg.isBlank()) continue;
            pathBuilder.append('/').append(seg);
            String curPath = pathBuilder.toString();
            Optional<DepartmentRecord> existing = findDepartmentByPath(tenantId, curPath);
            if (existing.isPresent()) {
                current = existing.get();
                parentId = current.id();
                continue;
            }
            jdbcTemplate.update(
                    "INSERT INTO sys_departments (id, tenant_id, parent_id, name, path, sort_order, status, created_at) " +
                    "VALUES (?, ?, ?, ?, ?, 0, 'ACTIVE', NOW()) ON CONFLICT (tenant_id, path) DO NOTHING",
                    UUID.randomUUID(), tenantId, parentId, "/public".equals(curPath) ? "公共知识库" : seg, curPath);
            current = findDepartmentByPath(tenantId, curPath).orElseThrow(() -> new IllegalStateException("并发创建部门失败: " + curPath));
            parentId = current.id();
        }
        if (current == null) throw new IllegalArgumentException("无法解析部门路径: " + rawPath);
        return current;
    }

    public Optional<DepartmentRecord> findDepartmentByPath(String tenantId, String path) {
        return jdbcTemplate.query("SELECT id, tenant_id, parent_id, name, path, sort_order, status, created_at FROM sys_departments WHERE tenant_id = ? AND path = ?", deptRowMapper, tenantId, path).stream().findFirst();
    }

    public List<UserDepartmentRecord> listPersistedUserDepartments(String tenantId, UUID userId) {
        return jdbcTemplate.query(
                "SELECT ud.id, ud.tenant_id, ud.user_id, ud.department_id, COALESCE(d.path, ud.dept_path) AS dept_path, ud.is_primary, ud.created_at " +
                "FROM sys_user_departments ud LEFT JOIN sys_departments d ON d.tenant_id = ud.tenant_id AND d.id = ud.department_id " +
                "WHERE ud.tenant_id = ? AND ud.user_id = ? ORDER BY ud.is_primary DESC, ud.created_at ASC",
                userDeptRowMapper, tenantId, userId);
    }

    @Transactional
    public boolean syncIdpUserDepartments(String tenantId, UUID userId, List<String> idpDeptPaths, String primaryDeptPath) {
        List<String> normalizedPaths = new ArrayList<>();
        Set<String> seen = new LinkedHashSet<>();
        if (idpDeptPaths != null) {
            for (String p : idpDeptPaths) {
                String norm = normalizeDeptPath(p);
                if (norm != null && !"/".equals(norm) && seen.add(norm)) normalizedPaths.add(norm);
            }
        }
        String normPrimary = normalizeDeptPath(primaryDeptPath);
        if ("/".equals(normPrimary)) normPrimary = null;

        List<UserDepartmentRecord> existing = listPersistedUserDepartments(tenantId, userId);
        if (existing.size() == normalizedPaths.size()) {
            Map<String, Boolean> existingPrimary = new LinkedHashMap<>();
            for (UserDepartmentRecord rec : existing) {
                String norm = normalizeDeptPath(rec.deptPath());
                if (norm != null) existingPrimary.put(norm, rec.isPrimary());
            }
            boolean allMatch = true;
            for (String path : normalizedPaths) {
                Boolean wasPrimary = existingPrimary.get(path);
                if (wasPrimary == null || wasPrimary != (normPrimary != null && path.equals(normPrimary))) {
                    allMatch = false;
                    break;
                }
            }
            if (allMatch) return false;
        }

        jdbcTemplate.update("DELETE FROM sys_user_departments WHERE tenant_id = ? AND user_id = ?", tenantId, userId);
        for (String path : normalizedPaths) {
            DepartmentRecord dept = ensureDepartmentPath(tenantId, path);
            boolean isPrimary = normPrimary != null && dept.path().equals(normPrimary);
            jdbcTemplate.update(
                    "INSERT INTO sys_user_departments (id, tenant_id, user_id, department_id, dept_path, is_primary, created_at) " +
                    "VALUES (?, ?, ?, ?, ?, ?, NOW()) ON CONFLICT (tenant_id, user_id, department_id) DO UPDATE SET dept_path = EXCLUDED.dept_path, is_primary = EXCLUDED.is_primary",
                    UUID.randomUUID(), tenantId, userId, dept.id(), dept.path(), isPrimary);
        }
        return true;
    }

    public static String normalizeDeptPath(String rawPath) {
        if (rawPath == null) return null;
        String trimmed = rawPath.trim();
        if (trimmed.isEmpty()) return null;
        if ("/".equals(trimmed)) return "/";
        if (!trimmed.startsWith("/")) return null;
        String cleaned = trimmed.replaceAll("/+", "/");
        return (cleaned.length() > 1 && cleaned.endsWith("/")) ? cleaned.substring(0, cleaned.length() - 1) : cleaned;
    }
}
