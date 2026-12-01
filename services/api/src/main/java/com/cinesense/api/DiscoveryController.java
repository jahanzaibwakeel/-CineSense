package com.cinesense.api;

import java.util.Map;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.client.RestClient;
import org.springframework.web.server.ResponseStatusException;

/** Public discovery API. The browser never calls the AI service or database directly. */
@RestController
@RequestMapping("/api/v1/discovery")
public final class DiscoveryController {
    private final RestClient ai;
    private final DiscoverySessionStore sessions;

    public DiscoveryController(@Value("${cinesense.ai.base-url:http://localhost:8001}") String aiBaseUrl,
                               DiscoverySessionStore sessions) {
        this.ai = AiServiceRestClient.create(aiBaseUrl);
        this.sessions = sessions;
    }

    @PostMapping("/sessions")
    public Map<String, Object> interpret(@RequestBody QueryBody body) {
        String query = validateQuery(body == null ? null : body.query());
        String sessionId = sessions.newId();
        Map<String, Object> intent = post("/internal/query/interpret",
                Map.of("query", query, "session_id", sessionId, "turn", 1));
        validateSessionIntent(sessionId, 1, intent);
        sessions.create(sessionId, intent);
        return Map.of("session_id", sessionId, "turn", 1, "intent", intent);
    }

    @PostMapping("/sessions/{sessionId}/refine")
    public Map<String, Object> refine(@PathVariable String sessionId, @RequestBody QueryBody body) {
        Map<String, Object> current = sessions.get(sessionId);
        String query = validateQuery(body == null ? null : body.query());
        Map<String, Object> intent = post("/internal/query/refine",
                Map.of("query", query, "session_id", sessionId, "intent", current));
        int turn = sessions.turn(sessionId) + 1;
        validateSessionIntent(sessionId, turn, intent);
        sessions.update(sessionId, intent);
        return Map.of("session_id", sessionId, "turn", turn, "intent", intent);
    }

    @PostMapping("/sessions/{sessionId}/clarifications")
    public Map<String, Object> resolve(@PathVariable String sessionId, @RequestBody ClarificationBody body) {
        Map<String, Object> current = sessions.get(sessionId);
        if (body == null || body.clarificationId() == null || body.answer() == null) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "clarification and answer are required");
        }
        Map<String, Object> intent = post("/internal/query/resolve", Map.of(
                "intent", current, "clarification_id", body.clarificationId(), "answer", body.answer()));
        validateSessionIntent(sessionId, sessions.turn(sessionId), intent);
        sessions.update(sessionId, intent);
        return Map.of("session_id", sessionId, "turn", sessions.turn(sessionId), "intent", intent);
    }

    @PutMapping("/sessions/{sessionId}/intent")
    public Map<String, Object> updateIntent(@PathVariable String sessionId, @RequestBody IntentBody body) {
        sessions.get(sessionId);
        if (body == null || body.intent() == null) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "intent is required");
        }
        int turn = sessions.turn(sessionId);
        validateSessionIntent(sessionId, turn, body.intent());
        Map<String, Object> validated = post("/internal/query/validate", body.intent());
        validateSessionIntent(sessionId, turn, validated);
        sessions.update(sessionId, validated);
        return Map.of("session_id", sessionId, "turn", turn, "intent", validated);
    }

    @PostMapping("/sessions/{sessionId}/search")
    public Map<String, Object> search(@PathVariable String sessionId, @RequestBody SearchBody body) {
        sessions.get(sessionId);
        if (body == null || body.intent() == null) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "intent is required");
        }
        int turn = sessions.turn(sessionId);
        validateSessionIntent(sessionId, turn, body.intent());
        Map<String, Object> intent = post("/internal/query/validate", body.intent());
        validateSessionIntent(sessionId, turn, intent);
        sessions.update(sessionId, intent);
        int limit = body.limit() == null ? 10 : body.limit();
        if (limit < 1 || limit > 20) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "limit must be between 1 and 20");
        }
        return post("/internal/discovery/search", Map.of("session_id", sessionId,
                "intent", intent, "limit", limit));
    }

    private Map<String, Object> post(String path, Map<String, ?> body) {
        @SuppressWarnings("unchecked")
        Map<String, Object> response = ai.post().uri(path).body(body).retrieve().body(Map.class);
        if (response == null) {
            throw new ResponseStatusException(HttpStatus.BAD_GATEWAY, "discovery service returned an empty response");
        }
        return response;
    }

    private static void validateSessionIntent(String sessionId, int turn, Map<String, Object> intent) {
        if (!"query-understanding-v1".equals(intent.get("schema_version"))
                || !sessionId.equals(intent.get("session_id"))
                || !(intent.get("turn") instanceof Number number) || number.intValue() != turn) {
            throw new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY, "intent does not match the active session");
        }
    }

    private static String validateQuery(String query) {
        if (query == null || query.trim().length() < 2 || query.length() > 500) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "query must contain 2 to 500 characters");
        }
        return query.trim();
    }

    public record QueryBody(String query) {}
    public record IntentBody(Map<String, Object> intent) {}
    public record SearchBody(Map<String, Object> intent, Integer limit) {}
    public record ClarificationBody(String clarificationId, String answer) {}
}
