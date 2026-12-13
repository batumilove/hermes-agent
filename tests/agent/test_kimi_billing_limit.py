"""Kimi billing-cycle refusal classification."""
import pytest

from agent.error_classifier import FailoverReason, classify_api_error
from tests.agent.test_error_classifier import MockAPIError

def _billing_cycle_error():
    return MockAPIError(
        "Error code: 403",
        status_code=403,
        body={
            "error": {
                "message": (
                    "You've reached your usage limit for this billing cycle. "
                    "Your quota will be refreshed in the next cycle."
                )
            }
        },
    )


@pytest.mark.parametrize("provider", ["kimi-coding", "kimi-coding-cn", "moonshot"])
def test_kimi_403_billing_cycle_usage_limit_classified_as_billing(provider):
    result = classify_api_error(_billing_cycle_error(), provider=provider)

    assert result.reason == FailoverReason.billing
    assert result.retryable is False
    assert result.should_rotate_credential is True
    assert result.should_fallback is True


def test_other_providers_keep_their_403_classification():
    result = classify_api_error(_billing_cycle_error(), provider="openai")
    assert result.reason is not FailoverReason.billing
