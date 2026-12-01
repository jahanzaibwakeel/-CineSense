package com.cinesense.api;

import java.util.Comparator;
import java.util.List;

/** Metric definitions for fully human-judged retrieved lists. Scores are ranking metrics, not probabilities. */
final class HumanEvaluationMetricCalculator {
    static final int K = 5;

    private HumanEvaluationMetricCalculator() {}

    static Metrics calculate(List<Judgment> judgments, Integer constraintScore) {
        if (judgments == null || judgments.isEmpty()) {
            throw new IllegalArgumentException("a non-empty fully judged result list is required");
        }
        if (judgments.stream().anyMatch(Judgment::needsReview)) {
            throw new IllegalArgumentException("result list still contains a judgment that needs review");
        }
        List<Judgment> ordered = judgments.stream().sorted(Comparator.comparingInt(Judgment::rank)).toList();
        int judgedTop = Math.min(K, ordered.size());
        int relevantCount = 0;
        int relevantTop = 0;
        double dcg = 0.0;
        double reciprocalRank = 0.0;
        for (Judgment judgment : ordered) {
            int gain = gain(judgment.category());
            boolean relevant = gain >= 3;
            if (relevant) {
                relevantCount++;
                if (reciprocalRank == 0.0) reciprocalRank = 1.0 / judgment.rank();
            }
            if (judgment.rank() <= K) {
                if (relevant) relevantTop++;
                dcg += discount(gain, judgment.rank());
            }
        }
        List<Integer> ideal = ordered.stream().map(item -> gain(item.category()))
                .sorted(Comparator.reverseOrder()).toList();
        double idcg = 0.0;
        for (int index = 0; index < Math.min(K, ideal.size()); index++) {
            idcg += discount(ideal.get(index), index + 1);
        }
        double precision = judgedTop == 0 ? 0.0 : relevantTop / (double) judgedTop;
        double recall = relevantCount == 0 ? 0.0 : relevantTop / (double) relevantCount;
        double ndcg = idcg == 0.0 ? 0.0 : dcg / idcg;
        Double constraintAccuracy = constraintScore == null ? null : constraintScore / 4.0;
        return new Metrics(precision, recall, ndcg, reciprocalRank, constraintAccuracy);
    }

    private static int gain(String category) {
        return switch (category) {
            case "HIGHLY_RELEVANT" -> 4;
            case "RELEVANT" -> 3;
            case "PARTIALLY_RELEVANT" -> 2;
            case "NOT_RELEVANT" -> 0;
            default -> throw new IllegalArgumentException("undetermined or unknown relevance labels cannot enter metrics");
        };
    }

    private static double discount(int gain, int rank) {
        return (Math.pow(2, gain) - 1) / (Math.log(rank + 1) / Math.log(2));
    }

    record Judgment(int rank, String category, boolean needsReview) {}
    record Metrics(double precisionAt5, double recallAt5, double ndcgAt5, double mrr, Double constraintAccuracy) {}
}
