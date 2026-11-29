package com.enterprise.rag.admin.identity;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.stereotype.Component;

import java.time.Duration;
import java.util.Objects;

/**
 * 基于 Spring Data Redis 的员工访问吊销与权限变更时间戳同步服务（仅保留实际读取的 auth:revoked: 与 auth:perm_changed_at:）。
 */
@Component
public class RedisRevocationSync {

    public static final String REVOKED_KEY_PREFIX = "auth:revoked:";
    public static final String PERM_CHANGED_KEY_PREFIX = "auth:perm_changed_at:";

    private final StringRedisTemplate redisTemplate;
    private final int defaultTtlSeconds;

    public RedisRevocationSync(
            StringRedisTemplate redisTemplate,
            @Value("${rag.redis.revocation-ttl-seconds:86400}") int defaultTtlSeconds
    ) {
        this.redisTemplate = Objects.requireNonNull(redisTemplate, "redisTemplate 不能为空");
        this.defaultTtlSeconds = Math.max(60, defaultTtlSeconds);
    }

    public void markUserRevoked(String userId) {
        markUserRevoked(userId, defaultTtlSeconds);
    }

    public void markUserRevoked(String userId, int ttlSeconds) {
        if (userId == null || userId.isBlank()) {
            throw new IllegalArgumentException("userId 不能为空");
        }
        String uid = userId.trim();
        int effTtl = Math.max(60, ttlSeconds);
        long nowMs = System.currentTimeMillis();
        redisTemplate.opsForValue().set(REVOKED_KEY_PREFIX + uid, "1", Duration.ofSeconds(effTtl));
        redisTemplate.opsForValue().set(
                PERM_CHANGED_KEY_PREFIX + uid,
                String.valueOf(nowMs),
                Duration.ofSeconds(Math.max(effTtl, defaultTtlSeconds))
        );
    }

    public void clearUserRevoked(String userId) {
        if (userId == null || userId.isBlank()) return;
        String uid = userId.trim();
        Boolean removed = redisTemplate.delete(REVOKED_KEY_PREFIX + uid);
        if (Boolean.TRUE.equals(removed)) {
            markPermissionChanged(uid, System.currentTimeMillis());
        }
    }

    public void markPermissionChanged(String userId, long changedEpochMilli) {
        if (userId == null || userId.isBlank()) {
            throw new IllegalArgumentException("userId 不能为空");
        }
        redisTemplate.opsForValue().set(
                PERM_CHANGED_KEY_PREFIX + userId.trim(),
                String.valueOf(changedEpochMilli),
                Duration.ofSeconds(defaultTtlSeconds)
        );
    }

    public long getPermissionChangedAtMs(String userId) {
        if (userId == null || userId.isBlank()) return 0L;
        String raw = redisTemplate.opsForValue().get(PERM_CHANGED_KEY_PREFIX + userId.trim());
        return (raw == null || raw.isBlank()) ? 0L : Long.parseLong(raw.trim());
    }

    public boolean isUserRevoked(String userId) {
        if (userId == null || userId.isBlank()) return true;
        return Boolean.TRUE.equals(redisTemplate.hasKey(REVOKED_KEY_PREFIX + userId.trim()));
    }
}
