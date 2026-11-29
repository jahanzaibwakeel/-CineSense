package com.cinesense.api;

import java.security.SecureRandom;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.Base64;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/** Anonymous discovery state is short lived, bounded, and held only in this process. */
@Component
public final class DiscoverySessionStore {
    private static final int MAX_SESSIONS = 2_000;
    private static final Duration TTL = Duration.ofMinutes(30);
    private final SecureRandom secureRandom = new SecureRandom();
    private final Clock clock;
    private final Map<String, Session> sessions = new HashMap<>();

    public DiscoverySessionStore() {
        this(Clock.systemUTC());
    }

    DiscoverySessionStore(Clock clock) {
        this.clock = clock;
    }

    public synchronized String newId() {
        byte[] bytes = new byte[32];
        secureRandom.nextBytes(bytes);
        return Base64.getUrlEncoder().withoutPadding().encodeToString(bytes);
    }

    public synchronized void create(String id, Map<String, Object> intent) {
        purgeExpired();
        if (sessions.size() >= MAX_SESSIONS) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "discovery session capacity reached");
        }
        sessions.put(id, new Session(copyMap(intent), Instant.now(clock)));
    }

    public synchronized Map<String, Object> get(String id) {
        purgeExpired();
        Session session = sessions.get(id);
        if (session == null) {
            throw new ResponseStatusException(HttpStatus.GONE, "discovery session expired or not found");
        }
        session.lastAccess = Instant.now(clock);
        return copyMap(session.intent);
    }

    public synchronized void update(String id, Map<String, Object> intent) {
        purgeExpired();
        Session session = sessions.get(id);
        if (session == null) {
            throw new ResponseStatusException(HttpStatus.GONE, "discovery session expired or not found");
        }
        if (!id.equals(intent.get("session_id"))) {
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "session mismatch");
        }
        session.intent = copyMap(intent);
        session.lastAccess = Instant.now(clock);
    }

    public synchronized int turn(String id) {
        Object value = get(id).get("turn");
        return value instanceof Number number ? number.intValue() : 0;
    }

    private void purgeExpired() {
        Instant cutoff = Instant.now(clock).minus(TTL);
        sessions.entrySet().removeIf(entry -> entry.getValue().lastAccess.isBefore(cutoff));
    }

    private static Map<String, Object> copyMap(Map<String, Object> source) {
        Map<String, Object> copy = new HashMap<>();
        source.forEach((key, value) -> copy.put(key, copyValue(value)));
        return copy;
    }

    private static Object copyValue(Object value) {
        if (value instanceof Map<?, ?> map) {
            Map<String, Object> copy = new HashMap<>();
            map.forEach((key, nested) -> copy.put(String.valueOf(key), copyValue(nested)));
            return copy;
        }
        if (value instanceof List<?> list) {
            return list.stream().map(DiscoverySessionStore::copyValue).toList();
        }
        return value;
    }

    private static final class Session {
        private Map<String, Object> intent;
        private Instant lastAccess;

        private Session(Map<String, Object> intent, Instant lastAccess) {
            this.intent = intent;
            this.lastAccess = lastAccess;
        }
    }
}
