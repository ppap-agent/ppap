"""One coding model and effort for every sitting in a Pure Audit run."""

from collections.abc import Mapping

CODING_KEYS = tuple("PPAP_MODEL_CODING_" + suffix for suffix in ("MODEL", "REASONING_EFFORT", "BASE_URL", "API_KEY"))


def coding_settings(env: Mapping[str, str]) -> tuple[str, str]:
    for key in CODING_KEYS:
        if not env.get(key, "").strip():
            raise SystemExit(f"Pure Audit 缺少 {key}")
    effort = env["PPAP_MODEL_CODING_REASONING_EFFORT"]
    if effort not in ("low", "medium", "high", "xhigh"):
        raise SystemExit("PPAP_MODEL_CODING_REASONING_EFFORT 应为 low、medium、high 或 xhigh")
    return "local/" + env["PPAP_MODEL_CODING_MODEL"], effort
