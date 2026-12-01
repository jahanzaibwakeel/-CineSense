package com.cinesense.api;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.util.List;
import org.junit.jupiter.api.Test;

class HumanEvaluationMetricCalculatorTest {
    @Test
    void computesBinaryPrecisionRecallAndGradedNdcgFromHumanLabels() {
        var metrics = HumanEvaluationMetricCalculator.calculate(List.of(
                new HumanEvaluationMetricCalculator.Judgment(1, "RELEVANT", false),
                new HumanEvaluationMetricCalculator.Judgment(2, "NOT_RELEVANT", false),
                new HumanEvaluationMetricCalculator.Judgment(3, "HIGHLY_RELEVANT", false),
                new HumanEvaluationMetricCalculator.Judgment(4, "PARTIALLY_RELEVANT", false)), 2);

        assertThat(metrics.precisionAt5()).isEqualTo(0.5);
        assertThat(metrics.recallAt5()).isEqualTo(1.0);
        assertThat(metrics.ndcgAt5()).isBetween(0.0, 1.0);
        assertThat(metrics.mrr()).isEqualTo(1.0);
        assertThat(metrics.constraintAccuracy()).isEqualTo(0.5);
    }

    @Test
    void doesNotCalculateMetricsForUnresolvedJudgmentsOrUnknownLabels() {
        assertThatThrownBy(() -> HumanEvaluationMetricCalculator.calculate(List.of(
                new HumanEvaluationMetricCalculator.Judgment(1, "CANNOT_DETERMINE", true)), null))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> HumanEvaluationMetricCalculator.calculate(List.of(
                new HumanEvaluationMetricCalculator.Judgment(1, "CANNOT_DETERMINE", false)), null))
                .isInstanceOf(IllegalArgumentException.class);
    }
}
