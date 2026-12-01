package com.cinesense.api;

import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.client.RestClient;
import org.springframework.web.server.ResponseStatusException;

/** Application-facing catalog discovery and browser-scoped explicit feedback. */
@RestController
@RequestMapping("/api/v1/catalog")
public final class CatalogDiscoveryController {
    private final JdbcTemplate jdbc;
    private final RestClient ai;

    public CatalogDiscoveryController(JdbcTemplate jdbc,
            @Value("${cinesense.ai.base-url:http://localhost:8000}") String aiBaseUrl) {
        this.jdbc = jdbc;
        this.ai = AiServiceRestClient.create(aiBaseUrl);
    }

    @GetMapping("/movies")
    public Map<String, Object> searchMovies(@RequestParam String query,
                                             @RequestParam(defaultValue = "10") int limit) {
        String normalized = query == null ? "" : query.trim();
        if (normalized.length() < 2 || normalized.length() > 200 || limit < 1 || limit > 20) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "query must contain 2 to 200 characters and limit must be 1 to 20");
        }
        return post("/internal/catalog/movies/search", Map.of("query", normalized, "limit", limit));
    }

    @GetMapping("/movies/{movieId}/similar")
    public Map<String, Object> similar(@PathVariable UUID movieId,
                                       @RequestParam(defaultValue = "10") int limit) {
        if (limit < 1 || limit > 20) throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "limit must be 1 to 20");
        return post("/internal/discovery/similar", Map.of("movie_id", movieId.toString(), "limit", limit));
    }

    @PutMapping("/movies/{movieId}/feedback")
    public Map<String, Object> saveFeedback(@PathVariable UUID movieId, @RequestBody FeedbackInput input) {
        if (input == null || input.profileId() == null || input.feedbackType() == null) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "profile_id and feedback_type are required");
        }
        String type = input.feedbackType().trim().toUpperCase();
        if (!List.of("LIKE", "DISLIKE", "SAVE", "DISMISS").contains(type)) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "unsupported feedback type");
        }
        if (jdbc.queryForObject("SELECT EXISTS(SELECT 1 FROM movies WHERE id=?)", Boolean.class, movieId) != Boolean.TRUE) {
            throw new ResponseStatusException(HttpStatus.NOT_FOUND, "movie not found");
        }
        jdbc.update("""
            INSERT INTO anonymous_movie_feedback(profile_id,movie_id,feedback_type) VALUES (?,?,?)
            ON CONFLICT(profile_id,movie_id) DO UPDATE SET feedback_type=excluded.feedback_type,updated_at=now()
            """, input.profileId(), movieId, type);
        return Map.of("profile_id", input.profileId(), "movie_id", movieId, "feedback_type", type, "saved", true);
    }

    @GetMapping("/for-you/{profileId}")
    public Map<String, Object> forYou(@PathVariable UUID profileId,
                                      @RequestParam(defaultValue = "10") int limit) {
        if (limit < 1 || limit > 20) throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "limit must be 1 to 20");
        List<String> preferred = jdbc.queryForList("SELECT movie_id::text FROM anonymous_movie_feedback WHERE profile_id=? AND feedback_type IN ('LIKE','SAVE') ORDER BY updated_at DESC LIMIT 20", String.class, profileId);
        List<String> excluded = jdbc.queryForList("SELECT movie_id::text FROM anonymous_movie_feedback WHERE profile_id=? AND feedback_type IN ('DISLIKE','DISMISS') ORDER BY updated_at DESC LIMIT 100", String.class, profileId);
        if (preferred.isEmpty()) throw new ResponseStatusException(HttpStatus.CONFLICT, "like or save a movie before requesting browser-personalized discoveries");
        return post("/internal/discovery/for-you", Map.of("profile_id", profileId.toString(),
                "preferred_movie_ids", preferred, "excluded_movie_ids", excluded, "limit", limit));
    }

    private Map<String, Object> post(String path, Map<String, ?> body) {
        try {
            @SuppressWarnings("unchecked") Map<String, Object> result = ai.post().uri(path).body(body).retrieve().body(Map.class);
            if (result == null) throw new IllegalStateException("AI service returned an empty response");
            return result;
        } catch (org.springframework.web.client.RestClientResponseException exception) {
            throw new ResponseStatusException(HttpStatus.valueOf(exception.getStatusCode().value()),
                    "catalog discovery service rejected the request");
        } catch (org.springframework.web.client.ResourceAccessException exception) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "catalog discovery service is unavailable");
        }
    }

    public record FeedbackInput(UUID profileId, String feedbackType) {}
}
