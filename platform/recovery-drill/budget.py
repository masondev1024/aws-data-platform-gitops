"""Plan a single shared, short-lived Seoul recovery experiment, including teardown."""
import argparse
import json
from decimal import Decimal, ROUND_CEILING

from foundation.guard import CLEANUP_HOURS, SESSION_HOURS as HOURS, deadlines

D = Decimal
CAP_KRW = 70_000
FX_FLOOR = 1600
VAT = D("1.10")
CARD_ALLOWANCE = D("1.02")
MONTH = D(730)


def estimate(usdkrw=FX_FLOOR, *, hours=HOURS):
    if type(usdkrw) is not int or usdkrw < FX_FLOOR:
        raise ValueError("use a conservative exchange rate of at least 1600 KRW/USD")
    if type(hours) is not int or hours not in (HOURS, 10):
        raise ValueError("expected the current or archived campaign duration")
    total_hours = hours
    hours = D(hours)
    # Seoul On-Demand. One campaign contains both arms and all retries.
    items = {
        "eks_standard_cluster": hours * D(".10"),
        "two_m7i_xlarge_nodes": hours * 2 * D(".2478"),
        "mysql_multi_az_and_reader": hours * (D(".104") + D(".052")),
        "two_zonal_nat_gateways": hours * 2 * D(".059"),
        "two_t3_micro_operator_probe": hours * 2 * D(".013"),
        "three_m7g_large_kafka_brokers": hours * 3 * D(".2508"),
        "broker_storage_300_gb": hours / MONTH * 300 * D(".114"),
        "alb_and_two_lcus": hours * (D(".0225") + 2 * D(".008")),
        "six_public_ipv4_allowance": hours * 6 * D(".005"),
        "ebs_and_rds_storage": hours / MONTH * (56 * D(".0912") + 20 * (D(".262") + D(".131"))),
        "two_arms_nat_16gb_and_cross_az": 16 * (D(".059") + D(".02")),
        "waf_and_200k_requests_total": hours / MONTH * 6 + D(".12"),
        "cloudwatch_ingest_two_gb": 2 * D(".76"),
        "kms_secrets_metrics_and_ecr": hours / MONTH * D("3.80") + D(".06"),
        "emr_batch_4vcpu_16gb_four_worker_group_hours": 4 * (4 * D(".060528") + 16 * D(".006643")),
        "athena_four_gb": D(".02"),
        "s3_logs_control_plane_and_other_requests": D("1.00"),
    }
    subtotal = sum(items.values())
    # Conservative allowances for bursts, setup overhang and deletion latency.
    reserve = D("8.00")
    total = subtotal + reserve
    krw = (total * usdkrw * VAT * CARD_ALLOWANCE).to_integral_value(rounding=ROUND_CEILING)
    return {
        "region": "ap-northeast-2", "campaigns": 1, "experiment_arms": 2,
        "total_hours_including_cleanup": total_hours, "cleanup_allowance_hours": CLEANUP_HOURS,
        "usdkrw": usdkrw, "vat_multiplier": str(VAT), "fx_fee_multiplier": str(CARD_ALLOWANCE),
        "usd_by_item": {name: str(value.quantize(D(".0001"))) for name, value in items.items()},
        "usage_usd": str(subtotal.quantize(D(".0001"))), "reserve_usd": str(reserve),
        "planning_krw_including_reserve": int(krw), "limit_krw": CAP_KRW, "within_budget": krw <= CAP_KRW,
    }


class BudgetExceeded(ValueError):
    def __init__(self, report):
        self.report = report
        super().__init__(f"R3 cumulative forecast {report['cumulative_planning_krw']} KRW exceeds {CAP_KRW} KRW")


def r3_cost_bound(*, prior_usd, today_usd, r1_allowance_usd, r2_upper_usd, admitted_today_usd=None):
    """Use verified disjoint prior days and one Nov 30 envelope, plus a single shared reserve.

    Admission sees CE before the new workload. Monitoring supplies that stored reading
    so later same-day CE can supersede the model without counting the R3 forecast twice.
    """
    amounts = [prior_usd, today_usd, r1_allowance_usd, r2_upper_usd]
    if admitted_today_usd is not None:
        amounts.append(admitted_today_usd)
    if not all(type(n) in (int, Decimal) and D(n).is_finite() and n >= 0 for n in amounts):
        raise ValueError("expected finite, nonnegative USD evidence")
    if not (prior_usd > 0 and r1_allowance_usd > 0 and r2_upper_usd > 0):
        raise ValueError("archived prior, R1 and R2 cost bounds are required")
    plan = estimate()
    usage, reserve = D(plan["usage_usd"]), D(plan["reserve_usd"])
    before_launch = today_usd if admitted_today_usd is None else admitted_today_usd
    archive = r1_allowance_usd + r2_upper_usd
    modeled_today = max(before_launch, archive) + usage
    covered_today = max(modeled_today, today_usd)
    cumulative = prior_usd + covered_today + reserve
    krw = int((cumulative * FX_FLOOR * VAT * CARD_ALLOWANCE).to_integral_value(rounding=ROUND_CEILING))
    report = dict(prior_usd=str(prior_usd), reported_today_usd=str(today_usd),
                  before_r3_reported_today_usd=str(before_launch), r1_allowance_usd=str(r1_allowance_usd),
                  r2_upper_usd=str(r2_upper_usd), archive_today_usd=str(archive), r3_usage_usd=str(usage),
                  modeled_today_usd=str(modeled_today), covered_today_usd=str(covered_today),
                  reserve_usd=str(reserve), cumulative_planning_usd=str(cumulative),
                  cumulative_planning_krw=krw, cap_krw=CAP_KRW, headroom_krw=CAP_KRW-krw)
    if krw > CAP_KRW:
        raise BudgetExceeded(report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--usdkrw", type=int, default=FX_FLOOR)
    args = parser.parse_args()
    try:
        result = estimate(args.usdkrw)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["within_budget"] else 2)
