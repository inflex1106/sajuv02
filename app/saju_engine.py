"""사주팔자 계산 래퍼.

계산 자체는 vendor/bazi/scripts/pai_pan.py (bazi-skill, MIT) 를 그대로 사용하고,
여기서는 다음만 덧붙인다.

1. 한국 시간 → 원본 엔진 입력 변환
   원본 엔진은 '베이징 시계 시각(UTC+8)'을 입력으로 받는다.
   한국 출생자는 Asia/Seoul 시간대(1954~61년 UTC+8:30, 서머타임 등 과거 이력 포함)로
   UTC를 구한 뒤, 출생지 경도로 '평균 태양시'(UTC + 경도/15시간)를 계산해서
   그 시각을 엔진에 넣는다. 서울(127°E)이면 KST보다 약 32분 이르다.
   - 일주/시주: 보정된 현지 태양시 기준 (한국 명리 관행)
   - 년주/월주 절기 경계: 엔진이 이 시각을 UTC+8로 해석하므로 최대 약 30분 오차가 생길 수 있다.
     절기 경계 ±24시간 안이면 엔진이 경고를 붙인다.
2. 한자 → 한글 독음, 오행 분포, 십신 한국어 표기
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_ENGINE_DIR = Path(__file__).resolve().parent.parent / "vendor" / "bazi" / "scripts"
sys.path.insert(0, str(_ENGINE_DIR))
import pai_pan  # noqa: E402

SEOUL = ZoneInfo("Asia/Seoul")

GAN_KO = dict(zip("甲乙丙丁戊己庚辛壬癸", "갑을병정무기경신임계"))
ZHI_KO = dict(zip("子丑寅卯辰巳午未申酉戌亥", "자축인묘진사오미신유술해"))
WUXING_KO = {"木": "목(나무)", "火": "화(불)", "土": "토(흙)", "金": "금(쇠)", "水": "수(물)"}
WUXING_SHORT = {"木": "목", "火": "화", "土": "토", "金": "금", "水": "수"}
ZHI_WUXING = dict(zip("子丑寅卯辰巳午未申酉戌亥", "水土木木土火火土金金土水"))
GAN_YINYANG = dict(zip("甲乙丙丁戊己庚辛壬癸", "양음양음양음양음양음"))
ZHI_ANIMAL = dict(zip("子丑寅卯辰巳午未申酉戌亥", "쥐 소 호랑이 토끼 용 뱀 말 양 원숭이 닭 개 돼지".split()))

SHISHEN_KO = {
    "比肩": "비견", "劫财": "겁재", "食神": "식신", "伤官": "상관", "偏财": "편재",
    "正财": "정재", "偏官": "편관", "正官": "정관", "偏印": "편인", "正印": "정인", "—": "일간(나)",
}
SHENSHA_KO = {
    "天乙贵人": "천을귀인", "天德": "천덕귀인", "月德": "월덕귀인", "文昌": "문창귀인", "学堂": "학당귀인",
    "词馆": "사관귀인", "天医": "천의성", "禄神": "건록", "羊刃": "양인", "金舆": "금여",
    "将星": "장성", "华盖": "화개", "驿马": "역마", "劫煞": "겁살", "灾煞": "재살", "亡神": "망신살",
    "桃花": "도화", "咸池": "도화(함지)", "孤辰": "고신", "寡宿": "과숙", "元辰": "원진", "血刃": "혈인",
    "空亡": "공망",
}
POS_KO = {"年": "년", "月": "월", "日": "일", "时": "시", "干": "간", "支": "지", "、": ", "}
WARN_KO = {
    "时辰未知": "출생 시간을 몰라 시주 없이 계산했어요.",
    "节气交界": "절기가 바뀌는 시점 근처라 월주가 달라질 수 있어요.",
    "立春前后": "입춘 근처 출생이라 년주(띠)가 달라질 수 있어요.",
    "校正后可能跨时辰": "출생 시각이 시진 경계 근처라 시주가 달라질 수 있어요.",
    "未提供具体时刻，子时按早子时（当日日柱）处理": "자시는 당일 일주(조자시)로 처리했어요.",
}

# 출생지 프리셋 (경도, 동경)
CITIES = {
    "서울": 126.98, "인천": 126.70, "수원": 127.03, "춘천": 127.73, "강릉": 128.90,
    "대전": 127.38, "청주": 127.49, "천안": 127.15, "전주": 127.15, "광주": 126.85,
    "목포": 126.39, "대구": 128.60, "포항": 129.37, "안동": 128.73, "부산": 129.08,
    "울산": 129.31, "창원": 128.68, "진주": 128.11, "제주": 126.53,
}


@dataclass
class BirthInput:
    year: int
    month: int
    day: int
    calendar: str  # "solar" | "lunar"
    leap_month: bool
    hour: int | None  # None = 모름
    minute: int | None
    sex: str  # "남" | "여"
    city: str | None
    longitude: float | None
    solar_time_correction: bool = True
    name: str | None = None


def _ko_pillar(gan: str, zhi: str) -> str:
    if gan == "未知":
        return "모름"
    return f"{GAN_KO[gan]}{ZHI_KO[zhi]}"


def _ko_canggan(text: str) -> str:
    # "己土、癸水、辛金" 같은 형식
    if text == "未知":
        return "모름"
    out = []
    for token in text.split("、"):
        g = token[0]
        out.append(f"{GAN_KO.get(g, g)}{WUXING_SHORT.get(token[1:], '')}")
    return " ".join(out)


def _ko_shensha(line: str) -> dict:
    # "- 天乙贵人 — 见于年支、时支 — 年干/日干查地支"
    parts = [p.strip() for p in line.lstrip("- ").split("—")]
    name = parts[0]
    where = parts[1].replace("见于", "") if len(parts) > 1 else ""
    for k, v in POS_KO.items():
        where = where.replace(k, v)
    return {"name": SHENSHA_KO.get(name, name), "hanja": name, "where": where}


def compute_chart(b: BirthInput, now: datetime | None = None) -> dict:
    sex_cn = "男" if b.sex == "남" else "女"

    # 1) 양력 날짜 확정
    lunar_display = None
    if b.calendar == "lunar":
        solar = pai_pan.lunar_to_solar(b.year, b.month, b.day, leap=b.leap_month)
        lunar_display = f"{b.year}년 {'윤' if b.leap_month else ''}{b.month}월 {b.day}일"
    else:
        solar = date(b.year, b.month, b.day)

    lon = b.longitude
    if lon is None and b.city in CITIES:
        lon = CITIES[b.city]
    if lon is None:
        lon = CITIES["서울"]

    notes: list[str] = []
    hour = minute = None
    engine_date = solar
    if b.hour is not None:
        local = datetime(solar.year, solar.month, solar.day, b.hour, b.minute or 0, tzinfo=SEOUL)
        utc = local.astimezone(timezone.utc)
        offset = local.utcoffset()
        offset_h = offset.total_seconds() / 3600
        if offset_h != 9:
            notes.append(f"출생 당시 한국 표준시는 UTC{offset_h:+g} 였어요 (서머타임/표준시 변경 반영).")
        if b.solar_time_correction:
            eff = utc + timedelta(hours=lon / 15.0)
            diff_min = round((eff.replace(tzinfo=None) - local.replace(tzinfo=None)).total_seconds() / 60)
            notes.append(f"출생지 경도 {lon:.2f}°E 기준 진태양시 보정: 시계 시각보다 {abs(diff_min)}분 {'이르게' if diff_min < 0 else '늦게'} 계산했어요.")
        else:
            # 보정 없이 한국 시계 시각 그대로 사용
            eff = local
        eff = eff.replace(tzinfo=None)
        engine_date, hour, minute = eff.date(), eff.hour, eff.minute
        corrected_text = eff.strftime("%Y-%m-%d %H:%M")
    else:
        corrected_text = None

    r = pai_pan.compute(
        solar_date=engine_date,
        hour=hour,
        minute=minute,
        shichen=None,
        sex=sex_cn,
        place=b.city,
        lunar_display=None,
        now=now,
    )

    p = r["pillars"]
    pillars = []
    counts = {k: 0 for k in "木火土金水"}
    for key, label in (("year", "년주"), ("month", "월주"), ("day", "일주"), ("hour", "시주")):
        gan, zhi, ss, cg = p[key]
        unknown = gan == "未知"
        if not unknown:
            counts[pai_pan.GAN_WUXING[pai_pan.GAN.index(gan)]] += 1
            counts[ZHI_WUXING[zhi]] += 1
        pillars.append({
            "label": label,
            "hanja": "" if unknown else gan + zhi,
            "korean": _ko_pillar(gan, zhi),
            "gan": None if unknown else {"hanja": gan, "ko": GAN_KO[gan], "wuxing": WUXING_SHORT[pai_pan.GAN_WUXING[pai_pan.GAN.index(gan)]], "yinyang": GAN_YINYANG[gan]},
            "zhi": None if unknown else {"hanja": zhi, "ko": ZHI_KO[zhi], "wuxing": WUXING_SHORT[ZHI_WUXING[zhi]], "animal": ZHI_ANIMAL[zhi]},
            "shishen": "모름" if unknown else SHISHEN_KO.get(ss, ss),
            "canggan": _ko_canggan(cg),
        })

    day_gan = p["day"][0]
    dayun = [
        {"seq": seq, "ages": ages.replace("岁", "세").replace("个月", "개월").replace("（小运）", ""),
         "hanja": gz.replace("（小运）", ""),
         "korean": _ko_pillar(gz[0], gz[1]) + (" (소운)" if "小运" in gz else "")}
        for seq, ages, gz in r["dayun_rows"]
    ]
    for d in dayun:
        if d["seq"] == "起运前":
            d["seq"] = "대운 전"

    warnings = []
    for w in dict.fromkeys(r["warnings"]):
        warnings.append(WARN_KO.get(w, w))

    if b.calendar == "lunar":
        lunar_text = lunar_display
    else:
        ly, lm, ld, leap = pai_pan.solar_to_lunar(solar.year, solar.month, solar.day)
        lunar_text = f"{ly}년 {'윤' if leap else ''}{lm}월 {ld}일"

    cur_year = r["current_year"]
    cur_gz = r["current_gz"]

    return {
        "input": {
            "name": b.name,
            "solar": solar.isoformat(),
            "lunar": lunar_text,
            "time": None if b.hour is None else f"{b.hour:02d}:{(b.minute or 0):02d}",
            "corrected_time": corrected_text,
            "sex": b.sex,
            "city": b.city,
            "longitude": lon,
        },
        "pillars": pillars,
        "day_master": {
            "hanja": day_gan,
            "ko": GAN_KO[day_gan],
            "wuxing": WUXING_KO[pai_pan.GAN_WUXING[pai_pan.GAN.index(day_gan)]],
            "yinyang": GAN_YINYANG[day_gan],
        },
        "zodiac": ZHI_ANIMAL[p["year"][1]],
        "wuxing_count": {WUXING_SHORT[k]: v for k, v in counts.items()},
        "dayun": {
            "direction": "순행" if r["forward"] else "역행",
            "start_age": r["qiyun_text"].replace("岁", "세").replace("个月", "개월"),
            "rows": dayun,
        },
        "current_year": {"year": cur_year, "hanja": cur_gz, "korean": _ko_pillar(cur_gz[0], cur_gz[1])},
        "shensha": [_ko_shensha(l) for l in r["shensha_lines"] if l.startswith("-") and "无" != l.strip("- ")],
        "warnings": warnings,
        "notes": notes,
        "engine_report": pai_pan.format_report(r),  # 원본 엔진 출력 (AI 근거 자료)
    }
