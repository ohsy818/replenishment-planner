#!/usr/bin/env python3
"""재보충 판단 및 발주 계획 계산기.

재고 조회 결과와 요청 정보를 받아 재보충 필요 여부, 추천 발주 수량,
희망 입고일, 긴급도, 판단 근거를 산출한다.

사용법:
    python3 plan_replenishment.py --json '{"requested_qty":100, ...}'
    python3 plan_replenishment.py --file input.json
    python3 plan_replenishment.py --file input.json --format text

입력이 리스트면 다품목으로 처리해 각 항목의 결과를 배열로 돌려준다.
"""

import argparse
import json
import math
import sys
from datetime import date, datetime, timedelta

DEFAULT_LEAD_TIME_DAYS = 7
DEFAULT_INSPECTION_BUFFER_DAYS = 2
# MOQ 때문에 필요량보다 이 비율 이상 더 발주하게 되면 과잉재고 경고를 낸다.
OVERBUY_WARN_RATIO = 1.5

URGENCY_ORDER = ["낮음", "보통", "높음", "매우 높음"]


def _bump(level: str, steps: int = 1) -> str:
    """긴급도를 한 단계 이상 올린다. 최상위에서는 그대로 유지."""
    i = min(URGENCY_ORDER.index(level) + steps, len(URGENCY_ORDER) - 1)
    return URGENCY_ORDER[i]


def _num(value, default=None):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError("수량 필드에 참/거짓 값이 들어왔습니다.")
    return float(value)


def _parse_date(value):
    if not value:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"날짜 형식을 인식할 수 없습니다: {value!r} (YYYY-MM-DD 권장)")


def _round_up_to_unit(qty: float, unit: float) -> float:
    if unit <= 0:
        return qty
    return math.ceil(qty / unit) * unit


def _fmt_qty(value: float):
    """정수로 떨어지면 int로 돌려 보고서를 깔끔하게 만든다."""
    if abs(value - round(value)) < 1e-9:
        return int(round(value))
    return round(value, 4)


def plan(payload: dict) -> dict:
    notes = []
    warnings = []

    item = payload.get("item") or payload.get("item_name") or ""
    item_code = payload.get("item_code") or ""

    requested = _num(payload.get("requested_qty"))
    available = _num(payload.get("available_qty"))
    if requested is None or available is None:
        raise ValueError("requested_qty와 available_qty는 필수입니다.")
    if requested < 0 or available < 0:
        raise ValueError("요청 수량과 가용재고는 음수일 수 없습니다.")

    safety = _num(payload.get("safety_stock"), None)
    if safety is None:
        safety = 0.0
        notes.append("안전재고 값이 없어 0으로 계산했습니다.")

    moq = _num(payload.get("moq"), None)
    if moq is None:
        moq = 0.0
        notes.append("최소 주문 수량(MOQ) 값이 없어 제약 없음으로 계산했습니다.")

    order_unit = _num(payload.get("order_unit"), None)
    if order_unit is None or order_unit <= 0:
        order_unit = 1.0
        if payload.get("order_unit") in (None, ""):
            notes.append("주문 단위 값이 없어 1로 계산했습니다.")

    lead_time = _num(payload.get("lead_time_days"), None)
    if lead_time is None:
        lead_time = float(DEFAULT_LEAD_TIME_DAYS)
        notes.append(f"리드타임 값이 없어 {DEFAULT_LEAD_TIME_DAYS}일로 가정했습니다.")

    buffer_days = _num(payload.get("inspection_buffer_days"), None)
    if buffer_days is None:
        buffer_days = float(DEFAULT_INSPECTION_BUFFER_DAYS)

    today = _parse_date(payload.get("today")) or date.today()
    use_date = _parse_date(payload.get("desired_use_date"))

    # --- 수량 계산 ---------------------------------------------------------
    required = requested + safety - available
    needed = required > 0

    result = {
        "item": item,
        "item_code": item_code,
        "replenishment_needed": needed,
        "required_qty": _fmt_qty(max(required, 0.0)),
        "recommended_order_qty": 0,
        "desired_receipt_date": None,
        "urgency": "낮음",
        "rationale": "",
        "warnings": warnings,
        "notes": notes,
        "calculation": {
            "formula": "필요 수량 = 요청 수량 + 안전재고 - 가용재고",
            "requested_qty": _fmt_qty(requested),
            "safety_stock": _fmt_qty(safety),
            "available_qty": _fmt_qty(available),
            "required_qty_raw": _fmt_qty(required),
            "moq": _fmt_qty(moq),
            "order_unit": _fmt_qty(order_unit),
            "lead_time_days": _fmt_qty(lead_time),
            "inspection_buffer_days": _fmt_qty(buffer_days),
            "today": today.isoformat(),
        },
    }

    if not needed:
        # 요청은 충족되지만 남는 재고가 안전재고 아래로 내려가는지 확인한다.
        remaining = available - requested
        if remaining < safety:
            gap = safety - remaining
            result["replenishment_needed"] = True
            required = gap
            needed = True
            result["required_qty"] = _fmt_qty(gap)
            notes.append(
                "요청 수량은 충족되지만 출고 후 잔여재고가 안전재고 아래로 내려가므로 "
                "안전재고 회복분을 발주 대상으로 잡았습니다."
            )
        else:
            result["rationale"] = (
                f"가용재고 {_fmt_qty(available)}개로 요청 수량 {_fmt_qty(requested)}개를 충족하고, "
                f"출고 후 잔여재고 {_fmt_qty(remaining)}개가 안전재고 {_fmt_qty(safety)}개 이상이므로 "
                "추가 구매가 필요하지 않습니다."
            )
            result["calculation"]["remaining_after_issue"] = _fmt_qty(remaining)
            return result

    order_qty = max(required, moq)
    order_qty = _round_up_to_unit(order_qty, order_unit)
    result["recommended_order_qty"] = _fmt_qty(order_qty)
    result["calculation"]["order_qty_after_moq_and_unit"] = _fmt_qty(order_qty)

    excess = order_qty - required
    if excess > 0:
        result["calculation"]["excess_over_required"] = _fmt_qty(excess)
    if moq > 0 and required > 0 and order_qty > required * OVERBUY_WARN_RATIO:
        warnings.append(
            f"최소 주문 수량/주문 단위 제약으로 필요 수량 {_fmt_qty(required)}개보다 "
            f"{_fmt_qty(excess)}개 많은 {_fmt_qty(order_qty)}개를 발주하게 됩니다. "
            "과잉재고 및 보관 비용을 확인하세요."
        )

    # --- 납기 계산 ---------------------------------------------------------
    slack = None
    if use_date:
        receipt_date = use_date - timedelta(days=int(buffer_days))
        result["desired_receipt_date"] = receipt_date.isoformat()
        result["calculation"]["desired_use_date"] = use_date.isoformat()
        days_available = (receipt_date - today).days
        slack = days_available - int(lead_time)
        result["calculation"]["days_until_receipt_date"] = days_available
        result["calculation"]["slack_days"] = slack

        if slack < 0:
            urgency = "매우 높음"
            warnings.append(
                f"리드타임 {_fmt_qty(lead_time)}일 기준으로 희망 입고일 {receipt_date.isoformat()}까지 "
                f"{abs(slack)}일 부족합니다. 분할 납품, 대체 공급사, 사용일 조정 중 하나를 검토하세요."
            )
        elif slack <= 2:
            urgency = "높음"
        elif slack <= 7:
            urgency = "보통"
        else:
            urgency = "낮음"
    else:
        urgency = "보통"
        notes.append("희망 사용일이 없어 긴급도를 보통으로 두었습니다. 사용일 확인이 필요합니다.")

    # 결품 위험은 납기 여유와 별개로 긴급도를 끌어올린다.
    if available < safety:
        urgency = _bump(urgency)
        warnings.append(
            f"현재 가용재고 {_fmt_qty(available)}개가 안전재고 {_fmt_qty(safety)}개 미달로, "
            "이미 결품 위험 구간입니다."
        )
    if available <= 0:
        urgency = _bump(urgency)
        warnings.append("가용재고가 0이므로 즉시 대응이 필요합니다.")

    result["urgency"] = urgency

    # --- 판단 근거 --------------------------------------------------------
    parts = [
        f"현재 가용재고 {_fmt_qty(available)}개로 요청 수량 {_fmt_qty(requested)}개와 "
        f"안전재고 {_fmt_qty(safety)}개를 충족할 수 없어 {_fmt_qty(required)}개 추가 구매가 필요합니다."
    ]
    if excess > 0:
        parts.append(
            f"최소 주문 수량 {_fmt_qty(moq)}개와 주문 단위 {_fmt_qty(order_unit)}개를 반영해 "
            f"{_fmt_qty(order_qty)}개를 발주합니다."
        )
    if result["desired_receipt_date"]:
        parts.append(
            f"희망 사용일 {use_date.isoformat()}에서 검사·적치 버퍼 {int(buffer_days)}일을 빼 "
            f"희망 입고일은 {result['desired_receipt_date']}이며, "
            f"리드타임 {_fmt_qty(lead_time)}일 대비 여유는 {slack}일입니다."
        )
    result["rationale"] = " ".join(parts)

    return result


def render_text(res: dict) -> str:
    lines = []
    if res.get("item") or res.get("item_code"):
        label = " ".join(x for x in [res.get("item", ""), f"({res['item_code']})" if res.get("item_code") else ""] if x)
        lines.append(f"품목: {label}")
    lines.append(f"재보충 필요: {'예' if res['replenishment_needed'] else '아니오'}")
    if res["replenishment_needed"]:
        lines.append(f"필요 수량: {res['required_qty']}개")
        lines.append(f"추천 발주 수량: {res['recommended_order_qty']}개")
        lines.append(f"희망 입고일: {res['desired_receipt_date'] or '미정 (희망 사용일 확인 필요)'}")
        lines.append(f"긴급도: {res['urgency']}")
    lines.append(f"판단 근거:\n  {res['rationale']}")
    if res["warnings"]:
        lines.append("경고:")
        lines.extend(f"  - {w}" for w in res["warnings"])
    if res["notes"]:
        lines.append("비고:")
        lines.extend(f"  - {n}" for n in res["notes"])
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="재보충 판단 및 발주 계획 계산기")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--json", help="입력 JSON 문자열 (객체 또는 배열)")
    src.add_argument("--file", help="입력 JSON 파일 경로 ('-'는 표준입력)")
    ap.add_argument("--format", choices=["json", "text"], default="json")
    args = ap.parse_args()

    if args.json:
        raw = args.json
    elif args.file == "-":
        raw = sys.stdin.read()
    else:
        with open(args.file, encoding="utf-8") as f:
            raw = f.read()

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"입력 JSON을 파싱할 수 없습니다: {e}", file=sys.stderr)
        return 2

    try:
        if isinstance(payload, list):
            results = [plan(p) for p in payload]
        else:
            results = plan(payload)
    except ValueError as e:
        print(f"입력 오류: {e}", file=sys.stderr)
        return 2

    if args.format == "text":
        if isinstance(results, list):
            print("\n\n".join(render_text(r) for r in results))
        else:
            print(render_text(results))
    else:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
