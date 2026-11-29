package com.cinesense.api;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.util.HashMap;
import java.util.Map;
import java.time.Clock;
import java.time.Instant;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.Test;
import org.springframework.web.server.ResponseStatusException;

class DiscoverySessionStoreTest {
    private final DiscoverySessionStore sessions = new DiscoverySessionStore();

    @Test
    void opaqueSessionsKeepIntentIsolatedAndRejectUnknownIds() {
        String first = sessions.newId();
        String second = sessions.newId();
        assertThat(first).hasSizeGreaterThan(30).isNotEqualTo(second);

        sessions.create(first, intent(first, "first request"));
        sessions.create(second, intent(second, "second request"));

        assertThat(sessions.get(first).get("original_query")).isEqualTo("first request");
        assertThat(sessions.get(second).get("original_query")).isEqualTo("second request");
        assertThatThrownBy(() -> sessions.get("x".repeat(40))).isInstanceOf(ResponseStatusException.class);
    }

    @Test
    void updateCannotMoveIntentAcrossSessionBoundary() {
        String first = sessions.newId();
        String second = sessions.newId();
        sessions.create(first, intent(first, "query"));

        assertThatThrownBy(() -> sessions.update(first, intent(second, "other session")))
                .isInstanceOf(ResponseStatusException.class);
        assertThat(sessions.get(first).get("original_query")).isEqualTo("query");
    }

    @Test
    void sessionsExpireAfterIdleTtl() {
        AtomicReference<Instant> now = new AtomicReference<>(Instant.parse("2026-11-29T00:00:00Z"));
        Clock clock = new Clock() {
            @Override public java.time.ZoneId getZone() { return java.time.ZoneOffset.UTC; }
            @Override public Clock withZone(java.time.ZoneId zone) { return this; }
            @Override public Instant instant() { return now.get(); }
        };
        DiscoverySessionStore expiring = new DiscoverySessionStore(clock);
        String id = expiring.newId();
        expiring.create(id, intent(id, "short-lived"));
        now.set(now.get().plusSeconds(31 * 60));

        assertThatThrownBy(() -> expiring.get(id)).isInstanceOf(ResponseStatusException.class);
    }

    private static Map<String, Object> intent(String sessionId, String query) {
        Map<String, Object> result = new HashMap<>();
        result.put("schema_version", "query-understanding-v1");
        result.put("session_id", sessionId);
        result.put("turn", 1);
        result.put("original_query", query);
        return result;
    }
}
