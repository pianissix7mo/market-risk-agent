"""Fetch, verify, deduplicate, localize, and compliance-check evidence-based health data for health-planet ("健康星球").

Single source of truth for the Chinese ``health-planet`` channel ("健康星球"),
scheduled 4x/week (Mon / Wed / Fri / Sun in America/Toronto) with zero fabricated
health folklore and strict fail-closed medical compliance checks:

- **Monday (``mon`` -> ``who_global_rank`` — WHO GHO OData API, keyless)**:
  * Endpoint: ``https://ghoapi.azureedge.net/api/<INDICATOR_CODE>``
  * Built-in catalog of 80+ unique WHO GHO topic keys (50+ verified official
    indicators across global high/low, Asia Top 5, and 10-year change slices:
    ``top5_high`` / ``top5_low`` / ``asia_top5`` / ``10yr_change_top5``; air
    quality is intentionally excluded because it belongs to ``global-cities``).
  * Retains evidence permanently and requires 365 days plus a material update in ``history/health-planet.json`` using
    ``who:<INDICATOR_CODE>:<slice>`` (also honoring bare ``<INDICATOR_CODE>:<slice>``
    and legacy ``who:<INDICATOR_CODE>`` keys) and raises a clear error prompting
    indicator expansion if all unseen keys are exhausted.

- **Wednesday (``wed`` -> ``usda_nutrition_rank`` — USDA FoodData Central API)**:
  * Powered by two decoupled official datasets:
    - ``data/usda_foods_catalog.json`` (165 everyday foods bound to official
      ``SR Legacy`` / ``Foundation`` / ``Survey (FNDDS)`` ``fdcId``s, strictly
      excluding ``Branded`` commercial noise, with offline-verified per-100g
      nutrients and calories).
    - ``data/usda_topics.json`` (58 non-repeating topics rotating across
      sub-category Top 5, nutrition assassin ranks, and counterintuitive PK /
      per-100-kcal nutrient density boards).
  * History-aware selector prioritizes unseen topics that avoid repeating the
    previous Wednesday's nutrient or food group.
  * Online mode prefers ``USDA_FDC_API_KEY`` and falls back to ``DEMO_KEY`` via
    a single batch ``POST https://api.nal.usda.gov/fdc/v1/foods`` call to
    live-recompute Top 5, seamlessly falling back to verified offline catalog
    values on rate-limit, network error, or offline runs, and recording exact
    referenced ``USDA FDC IDs`` in ``source_ref``.

- **Friday (``fri`` -> ``epmc_research_digest`` — Europe PMC REST API, keyless)**:
  * Endpoint: ``https://www.ebi.ac.uk/europepmc/webservices/rest/search``
  * Enforces ``HAS_ABSTRACT:Y`` and filters out non-original commentary/errata
    (``Letter`` / ``Comment`` / ``Editorial`` / ``Erratum`` / ``Correction``),
    prioritizing peer-reviewed ``Journal Article`` clinical/cohort/meta-analysis
    studies from top medical journals (The Lancet, BMJ, JAMA, NEJM, Nature Medicine).
  * Localizes English titles & key findings into Chinese via optional OpenAI-
    compatible LLM env vars (``LLM_API_KEY`` / ``OPENAI_API_KEY``) or structured
    Chinese framing + concise bilingual data highlights in zero-key mode; all
    translated/generated copy MUST pass the fail-closed banned-terms gate.

- **Sunday (``sun`` -> ``odphp_prevention_checklist`` — HHS/NIH ODPHP MyHealthfinder API v4, keyless)**:
  * Official endpoints: ``itemlist.json?Type=topic`` and ``topicsearch.json?TopicId=<id>``.
  * Applies blacklist/whitelist filtering to drop US-insurance/Medicare workflows,
    domestic-violence hotlines, and non-universal topics while retaining >= 55
    universal preventive/screening/lifestyle topics, localized with the same
    Chinese pipeline and post-translation fail-closed compliance check.

- **Fail-Closed Medical Compliance Gate**:
  * Rejects any payload missing non-empty ``source_name`` or ``source_ref``.
  * Recursively scans all visible text (including post-translation LLM copy)
    against a built-in medical banned-terms list (blocking absolute cure /
    anti-medication claims such as "根治", "包治百病", "替代药物", "停药", "抗癌神药").
  * Enforces the fixed medical disclaimer:
    ``仅供健康科普参考，不构成医疗诊断或治疗建议``.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
from typing import Any, Callable
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import requests

from shared import history_store, http_utils

def safe_api_error(provider: str, exc: BaseException) -> str:
    """Persist only fixed provider labels and safe categories/status, never URL/body/headers."""
    if isinstance(exc, requests.Timeout):
        kind = "timeout"
    elif isinstance(exc, requests.ConnectionError):
        kind = "connection_error"
    elif isinstance(exc, requests.HTTPError):
        kind = "http_error"
    elif isinstance(exc, requests.RequestException):
        kind = "request_error"
    elif isinstance(exc, ValueError):
        kind = "invalid_response"
    else:
        kind = "api_error"
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return f"{provider}: {kind}" + (f" HTTP {status}" if type(status) is int and 100 <= status <= 599 else "")


CHANNEL_SLUG = "health-planet"
CHANNEL_NAME = "健康星球"
CHANNEL_SUBTITLE = "循证健康数据科普"
MEDICAL_DISCLAIMER = "仅供健康科普参考，不构成医疗诊断或治疗建议"

CHANNEL_DIR = Path(__file__).resolve().parent
DATA_DIR = CHANNEL_DIR / "data"
USDA_FOODS_CATALOG_PATH = DATA_DIR / "usda_foods_catalog.json"
USDA_TOPICS_PATH = DATA_DIR / "usda_topics.json"
DEFAULT_OUTPUT_PATH = CHANNEL_DIR / "output" / "latest_data.json"
CHANNEL_TZ = ZoneInfo("America/Toronto")
WEEKDAYS_ZH = "一二三四五六日"
DEFAULT_LLM_TIMEOUT = 15.0

HEALTH_PLANET_USER_AGENT = (
    "HealthPlanetStudio/1.0 (+https://github.com/pianissix7mo/market-risk-agent; "
    "evidence-based-health-shorts)"
)

# API Endpoints
WHO_GHO_BASE_URL = "https://ghoapi.azureedge.net/api"
USDA_FDC_BASE_URL = "https://api.nal.usda.gov/fdc/v1"
EUROPE_PMC_SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
MYHEALTHFINDER_ITEMLIST_URL = "https://odphp.health.gov/myhealthfinder/api/v4/itemlist.json"
MYHEALTHFINDER_TOPIC_URL = "https://odphp.health.gov/myhealthfinder/api/v4/topicsearch.json"

# Allowed official non-commercial USDA FDC data types (strictly excluding Branded)
USDA_ALLOWED_DATA_TYPES: frozenset[str] = frozenset(
    {"Foundation", "SR Legacy", "Survey (FNDDS)"}
)
USDA_VALID_SUBTYPES: frozenset[str] = frozenset(
    {"category_top5", "assassin_rank", "density_pk"}
)

# 4x/week schedule routing (America/Toronto ISO weekday: Mon=1, Wed=3, Fri=5, Sun=7)
SCHEDULED_ISO_WEEKDAYS: frozenset[int] = frozenset({1, 3, 5, 7})
WEEKDAY_TO_SLOT: dict[int, str] = {
    1: "mon",
    3: "wed",
    5: "fri",
    7: "sun",
}
OFFDAY_FALLBACK_SLOT: dict[int, str] = {
    2: "mon",
    4: "wed",
    6: "fri",
}
VALID_SLOTS: tuple[str, ...] = ("mon", "wed", "fri", "sun")

SLOT_METADATA: dict[str, dict[str, str]] = {
    "mon": {
        "slot": "mon",
        "kind": "who_global_rank",
        "day_label_zh": "周一",
        "column_name_zh": "全球健康数据榜",
        "column_badge": "周一 · 全球健康数据榜",
        "source_family": "WHO GHO",
    },
    "wed": {
        "slot": "wed",
        "kind": "usda_nutrition_rank",
        "day_label_zh": "周三",
        "column_name_zh": "食物营养成分 Top 5",
        "column_badge": "周三 · 食物营养 Top 5",
        "source_family": "USDA FDC",
    },
    "fri": {
        "slot": "fri",
        "kind": "epmc_research_digest",
        "day_label_zh": "周五",
        "column_name_zh": "顶刊健康新研究速递",
        "column_badge": "周五 · 顶刊研究速递",
        "source_family": "Europe PMC",
    },
    "sun": {
        "slot": "sun",
        "kind": "odphp_prevention_checklist",
        "day_label_zh": "周日",
        "column_name_zh": "循证体检与预防清单",
        "column_badge": "周日 · 循证预防清单",
        "source_family": "NIH ODPHP",
    },
}

# Fail-closed medical compliance banned terms (absolute cure / anti-medical-advice claims)
# Match standalone, reviewed fields only. Never strip a clause out of longer copy.
EXACT_SAFETY_PHRASES = {
    "食物不能替代药物治疗": {"替代药物"},
    "切勿自行停药": {"停药", "自行停药"},
    "do not stop taking your medication": {"stop taking your medication"},
}

BANNED_MEDICAL_TERMS: tuple[str, ...] = (
    "根治",
    "包治百病",
    "替代药物",
    "停药",
    "自行停药",
    "抗癌神药",
    "特效神药",
    "神药",
    "药到病除",
    "100%治愈",
    "百分百治愈",
    "彻底治愈",
    "永不复发",
    "起死回生",
    "一招治愈",
    "防癌神效",
    "包治",
    "无需就医",
    "不用看医生",
    "偏方治百病",
    "秘方根除",
    "miracle cure",
    "100% cure",
    "guaranteed cure",
    "replace your medication",
    "stop taking your medication",
)

# ---------------------------------------------------------------------------
# Monday WHO GHO Catalog (85 unique <INDICATOR_CODE>:<slice> keys; 1.6+ years)
# ---------------------------------------------------------------------------

WHO_VALID_SLICES: tuple[str, ...] = (
    "top5_high",
    "top5_low",
    "asia_top5",
    "10yr_change_top5",
)

# Asian countries/regions (ISO 3166-1 alpha-3) for WHO ``asia_top5`` slices
ASIA_ISO3: frozenset[str] = frozenset(
    {
        "AFG", "ARE", "ARM", "AZE", "BGD", "BHR", "BRN", "BTN", "CHN", "CYP",
        "GEO", "HKG", "IDN", "IND", "IRN", "IRQ", "ISR", "JOR", "JPN", "KAZ",
        "KGZ", "KHM", "KOR", "KWT", "LAO", "LBN", "LKA", "MAC", "MDV", "MMR",
        "MNG", "MYS", "NPL", "OMN", "PAK", "PHL", "PRK", "PSE", "QAT", "SAU",
        "SGP", "SYR", "THA", "TJK", "TKM", "TLS", "TUR", "TWN", "UZB", "VNM",
        "YEM",
    }
)

# Minimum population threshold for WHO global rankings (prevents microstates from dominating rate/ratio boards).
WHO_MIN_POPULATION = 500_000
WHO_MICROSTATE_ISO3: frozenset[str] = frozenset(
    {
        # UN/WHO member microstates & tiny territories with population < 500,000
        "ABW", "AND", "ASM", "ATG", "BHS", "BLZ", "BMU", "BRB", "BRN", "COK",
        "CUW", "CYM", "DMA", "FRO", "FSM", "GIB", "GRD", "GRL", "GUM", "IMN",
        "ISL", "JEY", "KIR", "KNA", "LCA", "LIE", "MCO", "MHL", "MNP", "NCL",
        "NIU", "NRU", "PLW", "PYF", "SMR", "STP", "SXM", "SYC", "TCA", "TON",
        "TUV", "VAT", "VCT", "VGB", "VIR", "VUT", "WSM",
    }
)

# Number of recent Wednesday USDA runs whose Top 5 foods enter soft cooldown to avoid repeats (e.g. raw spinach/oysters).
USDA_FOOD_COOLDOWN_RUNS = 3

# 85 curated WHO GHO topic keys (51 verified official indicators × meaningful slices:
# top5_high, top5_low, asia_top5, 10yr_change_top5). Air quality is excluded (owned by global-cities).
WHO_INDICATORS: tuple[dict[str, Any], ...] = (
    # ---- Wave 1: 51 Primary Global Indicators (top5_high / top5_low) ----
    {
        "code": "WHOSIS_000001",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球出生预期寿命 Top 5",
        "subtitle_zh": "哪些国家/地区人均寿命领跑世界？",
        "metric_label_zh": "预期寿命",
        "unit": "岁",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "长寿寿命",
        "takeaway_zh": "预期寿命领跑国家普遍具备完善的初级医疗、低心血管早死率与较均衡的日常饮食结构。",
    },
    {
        "code": "WHOSIS_000002",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球健康预期寿命（HALE）Top 5",
        "subtitle_zh": "不止活得久，更看「健康无失能」年数",
        "metric_label_zh": "健康寿命",
        "unit": "岁",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "长寿寿命",
        "takeaway_zh": "健康预期寿命扣除慢性病与失能年数，更能反映中老年阶段的生活质量。",
    },
    {
        "code": "WHOSIS_000015",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球 60 岁后预期余寿 Top 5",
        "subtitle_zh": "步入 60 岁后，平均还能健康走过多少年？",
        "metric_label_zh": "60岁余寿",
        "unit": "年",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "长寿寿命",
        "takeaway_zh": "中老年慢病管理与定期体检是拉长 60 岁后高质量余寿的关键因素。",
    },
    {
        "code": "NCD_PAA",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球成年人身体活动不足率 Top 5",
        "subtitle_zh": "久坐与运动量未达 WHO 标准的国家分布",
        "metric_label_zh": "活动不足率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "运动代谢",
        "takeaway_zh": "WHO 建议成年人每周至少进行 150 分钟中等强度有氧运动，并结合 2 天肌肉力量练习。",
    },
    {
        "code": "NCD_HYP_PREVALENCE_A",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球 30–79 岁高血压患病率 Top 5",
        "subtitle_zh": "年龄标化后的全球高血压高发区域观察",
        "metric_label_zh": "患病率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "心血管慢病",
        "takeaway_zh": "高血压早期常无明显症状，定期家庭自测血压与控制钠摄入是最具循证依据的日常监测手段。",
    },
    {
        "code": "NCD_HYP_CONTROL_A",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球高血压有效控制率 Top 5",
        "subtitle_zh": "哪些国家把高血压长期管理做得最好？",
        "metric_label_zh": "达标控制率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "心血管慢病",
        "takeaway_zh": "高控制率往往源于早筛查、规范随访和长期坚持生活方式干预与医嘱管理。",
    },
    {
        "code": "NCD_HYP_TREATMENT_A",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球高血压规范治疗覆盖率 Top 5",
        "subtitle_zh": "30–79 岁确诊人群接受规范管理的比例",
        "metric_label_zh": "治疗覆盖率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "心血管慢病",
        "takeaway_zh": "提升知晓率与规范随访覆盖率，是全球降低心脑血管事件负担的核心公共卫生抓手。",
    },
    {
        "code": "NCD_HYP_DIAGNOSIS_A",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球高血压诊断知晓率 Top 5",
        "subtitle_zh": "哪些国家最早发现身边的“隐形高血压”？",
        "metric_label_zh": "诊断知晓率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "心血管慢病",
        "takeaway_zh": "定期量血压是提高高血压知晓率的第一步，很多患者在常规体检中才首次发现血压异常。",
    },
    {
        "code": "NCD_BMI_30A",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球成年人肥胖率（BMI≥30）Top 5",
        "subtitle_zh": "WHO 年龄标化成人肥胖率最高地区",
        "metric_label_zh": "成人肥胖率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "体重代谢",
        "takeaway_zh": "超加工食品占比上升与体力活动下降是全球肥胖率攀升的主要环境推手。",
    },
    {
        "code": "NCD_BMI_25A",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球成年人超重及以上比例 Top 5",
        "subtitle_zh": "BMI ≥ 25 人群占比最高的国家/地区",
        "metric_label_zh": "超重占比",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "体重代谢",
        "takeaway_zh": "除 BMI 外，腰围与体脂分布也是评估代谢健康的重要补充参考指标。",
    },
    {
        "code": "NCD_BMI_18A",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球成年人低体重率（BMI低于18.5）Top 5",
        "subtitle_zh": "营养不足与低体重人群集中区域统计",
        "metric_label_zh": "低体重率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "营养健康",
        "takeaway_zh": "体重并非越轻越好，过低 BMI 往往伴随肌肉量不足、免疫力下降与骨密度偏低风险。",
    },
    {
        "code": "NCD_BMI_MEAN",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球成年人平均 BMI 最高 Top 5",
        "subtitle_zh": "WHO 标化人均身体质量指数全球对比",
        "metric_label_zh": "平均BMI",
        "unit": "kg/m²",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "体重代谢",
        "takeaway_zh": "成年人理想 BMI 通常在 18.5–24.9 之间（东亚人群常建议关注 24 以下及腰围达标）。",
    },
    {
        "code": "NCD_BMI_PLUS2C",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球儿童青少年肥胖率 Top 5",
        "subtitle_zh": "5–19 岁青少年群体体重负担全球观察",
        "metric_label_zh": "青少年肥胖率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "儿童健康",
        "takeaway_zh": "从小减少含糖饮料、保证每天户外活动与充足睡眠，有助于建立长期健康的代谢习惯。",
    },
    {
        "code": "NCD_BMI_PLUS1C",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球儿童青少年超重率 Top 5",
        "subtitle_zh": "5–19 岁超重及以上比例全球分布",
        "metric_label_zh": "青少年超重率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "儿童健康",
        "takeaway_zh": "家庭餐桌结构与每日至少 60 分钟中高强度身体活动，是儿童体重健康管理的核心。",
    },
    {
        "code": "NCD_DIABETES_PREVALENCE_AGESTD",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球成年人糖尿病标化患病率 Top 5",
        "subtitle_zh": "全球血糖代谢负担最显著的国家/地区",
        "metric_label_zh": "糖尿病率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "血糖代谢",
        "takeaway_zh": "WHO 指出规律运动、全谷物高纤饮食与维持健康腰围可显著降低 2 型糖尿病发病风险。",
    },
    {
        "code": "NCD_DIABETES_TREATMENT_AGESTD",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球糖尿病规范治疗覆盖率 Top 5",
        "subtitle_zh": "哪些国家对糖友的规范医疗管理覆盖最全？",
        "metric_label_zh": "治疗覆盖率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "血糖代谢",
        "takeaway_zh": "早筛查、定期监测糖化血红蛋白（HbA1c）与遵医嘱规范管理，能显著减少远期并发症风险。",
    },
    {
        "code": "NCD_GLUC_04",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球空腹血糖升高率 Top 5",
        "subtitle_zh": "成年人空腹血糖 ≥ 7.0 mmol/L 标化占比",
        "metric_label_zh": "高血糖率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "血糖代谢",
        "takeaway_zh": "体检时同时关注空腹血糖与糖化血红蛋白（HbA1c），有助于更早发现血糖波动趋势。",
    },
    {
        "code": "NCD_CHOL_MEANNONHDL_A",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球非高密度脂蛋白胆固醇 Top 5",
        "subtitle_zh": "成年人平均 Non-HDL 胆固醇水平对比",
        "metric_label_zh": "均值",
        "unit": "mmol/L",
        "decimals": 2,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "血脂健康",
        "takeaway_zh": "减少反式脂肪与过量饱和脂肪、增加膳食纤维摄入，有助于维持更理想的血脂谱。",
    },
    {
        "code": "NCD_CHOL_MEANHDL_A",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球“好胆固醇”HDL 均值 Top 5",
        "subtitle_zh": "成年人高密度脂蛋白胆固醇平均水平榜",
        "metric_label_zh": "HDL均值",
        "unit": "mmol/L",
        "decimals": 2,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "血脂健康",
        "takeaway_zh": "规律有氧运动、戒烟与用不饱和脂肪替代反式脂肪，有助于维持健康的血脂平衡。",
    },
    {
        "code": "NCD_CHOL_MEANTOTALCHOL_A",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球成年人总胆固醇均值 Top 5",
        "subtitle_zh": "WHO 年龄标化血清总胆固醇偏高区域",
        "metric_label_zh": "总胆固醇",
        "unit": "mmol/L",
        "decimals": 2,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "血脂健康",
        "takeaway_zh": "血脂评估不能只看总胆固醇，需结合 LDL-C、Non-HDL 与甘油三酯由医生综合判断。",
    },
    {
        "code": "M_Est_smk_curr_std",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球成年人当前吸烟率 Top 5",
        "subtitle_zh": "WHO 年龄标化烟草吸食率最高榜单",
        "metric_label_zh": "吸烟率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "烟草防控",
        "takeaway_zh": "烟草使用是全球可预防慢病的首要危险因素之一，任何年龄戒烟都能带来明确健康收益。",
    },
    {
        "code": "M_Est_cig_curr_std",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球成年人卷烟使用率 Top 5",
        "subtitle_zh": "按年龄标化统计的全球卷烟使用现状",
        "metric_label_zh": "卷烟使用率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "烟草防控",
        "takeaway_zh": "不仅主动吸烟，长期暴露于二手烟环境同样会增加心血管与呼吸道负担。",
    },
    {
        "code": "TOBACCO_0000000192",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "全球 15 岁以上烟草使用率最低 Top 5",
        "subtitle_zh": "哪些国家实现了最低的无烟健康表现？",
        "metric_label_zh": "烟草使用率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "烟草防控",
        "takeaway_zh": "无烟公共空间政策与戒烟门诊支持是降低人群烟草依赖的重要公共卫生实践。",
    },
    {
        "code": "SA_0000001688",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球人均年纯酒精消费量 Top 5",
        "subtitle_zh": "15 岁以上人均纯酒精摄入量（升/年）",
        "metric_label_zh": "纯酒精/年",
        "unit": "L",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "饮酒风险",
        "takeaway_zh": "WHO 明确指出酒精摄入不存在绝对安全阈值，减少饮酒频次与单次饮酒量均有直接益处。",
    },
    {
        "code": "NCDMORT3070",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "全球 30–70 岁慢病早死率最低 Top 5",
        "subtitle_zh": "心脑血管、肿瘤、糖尿病等早死风险最低榜",
        "metric_label_zh": "早死概率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "慢病防控",
        "takeaway_zh": "把血压、血脂、血糖与早癌筛查落在 30–70 岁关键窗口期，是降低过早死亡的核心策略。",
    },
    {
        "code": "NCD_PAC",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "全球成年人运动最活跃 Top 5（不足率最低）",
        "subtitle_zh": "哪些国家的成年人日常活动量最达标？",
        "metric_label_zh": "不足率仅",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "运动代谢",
        "takeaway_zh": "步行通勤、骑行基础设施与日常碎片化活动能有效提升整个人群的体力活动达标率。",
    },
    {
        "code": "HWF_0001",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球每万人执业医生数 Top 5",
        "subtitle_zh": "人均医生资源最充沛的国家/地区",
        "metric_label_zh": "医生密度",
        "unit": "人/万",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "医疗资源",
        "takeaway_zh": "充沛的基层全科医生与分级诊疗体系，能帮助居民在疾病早期获得及时评估。",
    },
    {
        "code": "HWF_0006",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球每万人护理人员数 Top 5",
        "subtitle_zh": "专业护理与助产人力配置全球排行",
        "metric_label_zh": "护理密度",
        "unit": "人/万",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "医疗资源",
        "takeaway_zh": "高水平护理团队是术后康复、慢病随访与老年长期照护质量的关键支撑。",
    },
    {
        "code": "HWF_0010",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球每万人牙科医生数 Top 5",
        "subtitle_zh": "口腔预防保健人力最密集的地区",
        "metric_label_zh": "牙医密度",
        "unit": "人/万",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "口腔健康",
        "takeaway_zh": "口腔健康与全身炎症及心血管健康密切相关，建议每年至少进行 1 次规范口腔检查。",
    },
    {
        "code": "HWF_0014",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球每万人药师密度 Top 5",
        "subtitle_zh": "临床合理用药服务人力排行",
        "metric_label_zh": "药师密度",
        "unit": "人/万",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "用药安全",
        "takeaway_zh": "多重用药人群定期向医生或药师核对药物清单，可有效降低重复用药与相互作用风险。",
    },
    {
        "code": "WHS6_102",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球每万人医院床位数 Top 5",
        "subtitle_zh": "住院医疗承载力最高的国家/地区",
        "metric_label_zh": "床位密度",
        "unit": "张/万",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "医疗资源",
        "takeaway_zh": "医院床位密度反映了急性救治与康复住院的硬件承载能力，各地区也因老龄化结构而异。",
    },
    {
        "code": "UHC_INDEX_REPORTED",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球全民健康覆盖指数（UHC）Top 5",
        "subtitle_zh": "WHO 衡量基本医疗服务可及性的综合得分",
        "metric_label_zh": "UHC指数",
        "unit": "分",
        "decimals": 0,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "公共卫生",
        "takeaway_zh": "UHC 指数综合评估妇幼保健、传染病防控、慢病管理与基础服务能力（满分 100）。",
    },
    {
        "code": "GHED_CHEGDP_SHA2011",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球卫生总费用占 GDP 比重 Top 5",
        "subtitle_zh": "各国在医疗卫生领域的经济投入占比",
        "metric_label_zh": "占GDP比重",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "卫生经济",
        "takeaway_zh": "卫生支出占比高并不自动等同于更高预期寿命，预防保健与资金使用效率同样关键。",
    },
    {
        "code": "GHED_OOPSCHE_SHA2011",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "全球个人自费医疗占比最低 Top 5",
        "subtitle_zh": "哪些国家看病自掏腰包的比例最低？",
        "metric_label_zh": "自费占比",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "卫生经济",
        "takeaway_zh": "较低的个人自费占比通常意味着更完善的社会医疗保障分担机制，减少家庭因病致贫压力。",
    },
    {
        "code": "NUTRITION_ANAEMIA_REPRODUCTIVEAGE_PREV",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "育龄女性贫血率最低 Top 5",
        "subtitle_zh": "15–49 岁女性铁营养与血红蛋白健康榜",
        "metric_label_zh": "贫血率仅",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "女性营养",
        "takeaway_zh": "均衡摄入瘦肉、豆类与富含维 C 的蔬果，配合常规血常规体检，有助于及早识别缺铁趋势。",
    },
    {
        "code": "NUTRITION_ANAEMIA_PREGNANT_PREV",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "孕期女性贫血率最低 Top 5",
        "subtitle_zh": "全球孕产营养监测表现领先的国家/地区",
        "metric_label_zh": "孕期贫血率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "母婴营养",
        "takeaway_zh": "孕期对铁和叶酸需求显著升高，按时产检并遵医嘱科学补充是守护母婴健康的关键。",
    },
    {
        "code": "NUTRITION_ANAEMIA_CHILDREN_PREV",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "学龄前儿童贫血率最低 Top 5",
        "subtitle_zh": "6–59 月龄婴幼儿铁营养保障表现榜",
        "metric_label_zh": "贫血率仅",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "儿童营养",
        "takeaway_zh": "科学添加富含铁的辅食与定期儿保监测，是预防婴幼儿期营养性贫血的重要措施。",
    },
    {
        "code": "MDG_0000000001",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "全球婴儿死亡率最低 Top 5",
        "subtitle_zh": "衡量围产期医疗与公共卫生水平的金标准",
        "metric_label_zh": "千分比",
        "unit": "‰",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "妇幼健康",
        "takeaway_zh": "规范产检、新生儿筛查与清洁安全分娩体系是降低婴儿死亡率的关键基石。",
    },
    {
        "code": "WHOSIS_000003",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "全球新生儿健康保障 Top 5（死亡率最低）",
        "subtitle_zh": "出生 28 天内围产医疗水平领先地区",
        "metric_label_zh": "新生儿千分比",
        "unit": "‰",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "妇幼健康",
        "takeaway_zh": "早产救治能力、产前规范评估与专业助产服务直接决定新生儿早期健康水平。",
    },
    {
        "code": "MDG_0000000007",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "全球 5 岁以下儿童健康保障 Top 5",
        "subtitle_zh": "每千名活产儿 5 岁前死亡率最低国家",
        "metric_label_zh": "千分比",
        "unit": "‰",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "儿童健康",
        "takeaway_zh": "计划免疫、营养保障与安全饮水共同构筑了早期儿童生存与发育的防线。",
    },
    {
        "code": "MDG_0000000026",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "全球孕产妇分娩安全保障 Top 5",
        "subtitle_zh": "每 10 万活产孕产妇死亡率最低国家",
        "metric_label_zh": "每10万活产",
        "unit": "例",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "妇幼健康",
        "takeaway_zh": "高质量产前检查、妊娠高血压与血糖早筛及危重症救治网络是母婴安全的核心保障。",
    },
    {
        "code": "WHS4_100",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球百白破疫苗（DTP3）覆盖率 Top 5",
        "subtitle_zh": "WHO/UNICEF 评估的 1 岁儿童基础免疫率",
        "metric_label_zh": "接种率",
        "unit": "%",
        "decimals": 0,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "免疫预防",
        "takeaway_zh": "按国家免疫规划程序按时完成基础接种，是预防多种儿童严重传染病的循证基石。",
    },
    {
        "code": "WHS4_117",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球乙肝疫苗（HepB3）覆盖率 Top 5",
        "subtitle_zh": "1 岁儿童全程乙肝免疫覆盖表现",
        "metric_label_zh": "接种率",
        "unit": "%",
        "decimals": 0,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "免疫预防",
        "takeaway_zh": "全程接种乙肝疫苗并适时检查表面抗体，是预防慢性乙肝感染及远期肝病负担的有效措施。",
    },
    {
        "code": "MCV2",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球麻疹第 2 剂疫苗（MCV2）覆盖率 Top 5",
        "subtitle_zh": "筑牢群体免疫屏障的两剂次接种表现",
        "metric_label_zh": "接种率",
        "unit": "%",
        "decimals": 0,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "免疫预防",
        "takeaway_zh": "麻疹传染性极强，完成推荐的两剂次接种可大幅巩固长期免疫保护力。",
    },
    {
        "code": "PCV3",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球肺炎球菌疫苗（PCV3）覆盖率 Top 5",
        "subtitle_zh": "婴幼儿呼吸道细菌感染免疫预防榜",
        "metric_label_zh": "接种率",
        "unit": "%",
        "decimals": 0,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "免疫预防",
        "takeaway_zh": "规范接种肺炎球菌疫苗可有效降低婴幼儿与高龄人群发生侵袭性肺炎球菌感染的风险。",
    },
    {
        "code": "WHS4_544",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球灭活脊灰疫苗（IPV）覆盖率 Top 5",
        "subtitle_zh": "全球巩固无脊灰防线的基础接种榜单",
        "metric_label_zh": "接种率",
        "unit": "%",
        "decimals": 0,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "免疫预防",
        "takeaway_zh": "持续保持高水平脊灰疫苗接种率，是全球彻底巩固无脊髓灰质炎成果的必要条件。",
    },
    {
        "code": "MDG_0000000020",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "全球结核病发病率最低 Top 5",
        "subtitle_zh": "每 10 万人年均结核新发病例最低榜",
        "metric_label_zh": "每10万人",
        "unit": "例",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "传染防控",
        "takeaway_zh": "室内常通风、出现连续 2 周以上咳嗽咳痰及时就医排查，是日常防控呼吸道感染的好习惯。",
    },
    {
        "code": "WSH_WATER_SAFELY_MANAGED",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球安全管理饮用水普及率 Top 5",
        "subtitle_zh": "清洁安全饮用水覆盖度最高的国家/地区",
        "metric_label_zh": "普及率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "环境卫生",
        "takeaway_zh": "安全洁净的饮用水基础设施是减少肠道传染病、保障全人群基础健康的前提条件。",
    },
    {
        "code": "WSH_SANITATION_SAFELY_MANAGED",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球安全卫生设施普及率 Top 5",
        "subtitle_zh": "生活污水与卫生设施安全管理覆盖榜",
        "metric_label_zh": "普及率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "环境卫生",
        "takeaway_zh": "完善的卫生设施与勤洗手等个人卫生习惯协同作用，可大幅降低感染性疾病传播风险。",
    },
    {
        "code": "WSH_HYGIENE_BASIC",
        "slice": "top5_high",
        "is_legacy_primary": True,
        "title_zh": "全球家庭基础洗手设施普及率 Top 5",
        "subtitle_zh": "家中配备流动水与肥皂洗手条件的比例",
        "metric_label_zh": "普及率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "环境卫生",
        "takeaway_zh": "饭前便后用流动水和肥皂规范洗手至少 20 秒，是性价比最高的日常防病习惯之一。",
    },
    {
        "code": "RS_198",
        "slice": "top5_low",
        "is_legacy_primary": True,
        "title_zh": "全球道路交通致死率最低 Top 5",
        "subtitle_zh": "每 10 万人道路交通伤害死亡率最低榜",
        "metric_label_zh": "每10万人",
        "unit": "人",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "伤害预防",
        "takeaway_zh": "正确佩戴安全带、儿童安全座椅与骑行头盔，是公共卫生中成本效益极高的防护习惯。",
    },

    # ---- Wave 2: Asia Regional Slices (asia_top5 — 14 unique keys) ----
    {
        "code": "WHOSIS_000001",
        "slice": "asia_top5",
        "title_zh": "亚洲出生预期寿命 Top 5",
        "subtitle_zh": "亚洲长寿高地分布，哪些国家/地区领跑？",
        "metric_label_zh": "预期寿命",
        "unit": "岁",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "亚洲长寿榜",
        "takeaway_zh": "东亚与新加坡等地区预期寿命居全球前列，与低肥胖率、鱼蔬豆类饮食和定期早筛密不可分。",
    },
    {
        "code": "WHOSIS_000002",
        "slice": "asia_top5",
        "title_zh": "亚洲健康预期寿命（HALE）Top 5",
        "subtitle_zh": "亚洲各地区“高质量无失能寿命”对比",
        "metric_label_zh": "健康寿命",
        "unit": "岁",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "亚洲长寿榜",
        "takeaway_zh": "拉近健康预期寿命与总预期寿命的差距，关键在于中年期控血压、控腰围与坚持力量训练。",
    },
    {
        "code": "WHOSIS_000015",
        "slice": "asia_top5",
        "title_zh": "亚洲 60 岁后预期余寿 Top 5",
        "subtitle_zh": "亚洲银发人群步入 60 岁后的平均余寿对比",
        "metric_label_zh": "60岁余寿",
        "unit": "年",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "亚洲长寿榜",
        "takeaway_zh": "60 岁后坚持适度步频快走、足量优质蛋白摄入与防跌倒训练，有助维持独立生活能力。",
    },
    {
        "code": "NCD_PAA",
        "slice": "asia_top5",
        "title_zh": "亚洲成年人身体活动不足率 Top 5",
        "subtitle_zh": "亚洲哪些国家/地区久坐与运动不足最突出？",
        "metric_label_zh": "活动不足率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "亚洲运动榜",
        "takeaway_zh": "久坐办公与气候炎热地区的居民更需安排室内快走或抗阻训练，每坐 1 小时起身活动几分钟。",
    },
    {
        "code": "NCD_HYP_PREVALENCE_A",
        "slice": "asia_top5",
        "title_zh": "亚洲 30–79 岁高血压患病率 Top 5",
        "subtitle_zh": "亚洲区域高血压标化患病率观察",
        "metric_label_zh": "患病率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "亚洲慢病榜",
        "takeaway_zh": "亚洲传统调味常偏高钠，使用控盐勺、少喝高盐汤底并多吃深绿叶菜是实用的日常减盐策略。",
    },
    {
        "code": "NCD_HYP_CONTROL_A",
        "slice": "asia_top5",
        "title_zh": "亚洲高血压有效控制率 Top 5",
        "subtitle_zh": "亚洲哪些国家把高血压长期达标做得最好？",
        "metric_label_zh": "达标控制率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "亚洲慢病榜",
        "takeaway_zh": "规律家庭自测血压、记录早晚读数并按医嘱复诊微调方案，是长期稳定达标的关键。",
    },
    {
        "code": "NCD_BMI_30A",
        "slice": "asia_top5",
        "title_zh": "亚洲成年人肥胖率（BMI≥30）Top 5",
        "subtitle_zh": "亚洲各地区成年人肥胖负担横向对比",
        "metric_label_zh": "成人肥胖率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "亚洲代谢榜",
        "takeaway_zh": "亚洲人群在较低 BMI 时即可能出现内脏脂肪偏高，除体重外建议同步监测腰围与血糖血脂。",
    },
    {
        "code": "NCD_DIABETES_PREVALENCE_AGESTD",
        "slice": "asia_top5",
        "title_zh": "亚洲成年人糖尿病患病率 Top 5",
        "subtitle_zh": "亚洲血糖代谢高负担区域 WHO 统计",
        "metric_label_zh": "糖尿病率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "亚洲代谢榜",
        "takeaway_zh": "精制碳水比例偏高加久坐易加重餐后血糖波动，先吃蔬菜蛋白再吃主食并饭后散步 15 分钟更友好。",
    },
    {
        "code": "M_Est_smk_curr_std",
        "slice": "asia_top5",
        "title_zh": "亚洲成年人当前吸烟率 Top 5",
        "subtitle_zh": "亚洲烟草暴露负担最重的区域观察",
        "metric_label_zh": "吸烟率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "亚洲控烟榜",
        "takeaway_zh": "寻求专业戒烟门诊评估与行为支持，戒烟成功率显著高于单纯凭意志力硬扛。",
    },
    {
        "code": "SA_0000001688",
        "slice": "asia_top5",
        "title_zh": "亚洲人均年纯酒精消费量 Top 5",
        "subtitle_zh": "亚洲 15 岁以上人均纯酒精摄入对比",
        "metric_label_zh": "纯酒精/年",
        "unit": "L",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "亚洲饮酒榜",
        "takeaway_zh": "东亚人群携带乙醛脱氢酶变异（喝酒易脸红）比例较高，饮酒带来的食管与肝脏负担更需警惕。",
    },
    {
        "code": "NCDMORT3070",
        "slice": "asia_top5",
        "title_zh": "亚洲 30–70 岁慢病早死率最低 Top 5",
        "subtitle_zh": "亚洲慢病综合防控表现最出色的 5 个地区",
        "metric_label_zh": "早死概率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "亚洲慢病榜",
        "takeaway_zh": "中青年期建立规范体检习惯，把慢病防线前移至 30–50 岁，是降低过早健康损失的根本。",
    },
    {
        "code": "HWF_0001",
        "slice": "asia_top5",
        "title_zh": "亚洲每万人执业医生数 Top 5",
        "subtitle_zh": "亚洲各国人均医生配置密度排行",
        "metric_label_zh": "医生密度",
        "unit": "人/万",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "亚洲医疗榜",
        "takeaway_zh": "合理利用社区全科与常规慢病随访服务，能让有限的专科医疗资源发挥更高效率。",
    },
    {
        "code": "UHC_INDEX_REPORTED",
        "slice": "asia_top5",
        "title_zh": "亚洲全民健康覆盖指数（UHC）Top 5",
        "subtitle_zh": "亚洲基础医疗服务可及性得分最高榜",
        "metric_label_zh": "UHC指数",
        "unit": "分",
        "decimals": 0,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "亚洲公卫榜",
        "takeaway_zh": "高 UHC 得分通常伴随完善的免疫规划、普及的基层筛查与更可负担的基本慢病管理。",
    },
    {
        "code": "WHS6_102",
        "slice": "asia_top5",
        "title_zh": "亚洲每万人医院床位数 Top 5",
        "subtitle_zh": "亚洲住院医疗硬件承载力对比",
        "metric_label_zh": "床位密度",
        "unit": "张/万",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "亚洲医疗榜",
        "takeaway_zh": "日韩等深度老龄化国家床位密度显著偏高，反映康复与长期照护需求的持续增长。",
    },

    # ---- Wave 3: Complementary Low/High Perspective Slices (8 unique keys) ----
    {
        "code": "NCD_BMI_30A",
        "slice": "top5_low",
        "title_zh": "全球成年人肥胖率最低 Top 5",
        "subtitle_zh": "哪些国家保持着全球最低的成人肥胖比例？",
        "metric_label_zh": "成人肥胖率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "体重代谢",
        "takeaway_zh": "天然少加工食材占比高、日常步行多与份量节制，是低肥胖率地区的常见生活特征。",
    },
    {
        "code": "NCD_HYP_PREVALENCE_A",
        "slice": "top5_low",
        "title_zh": "全球高血压患病率最低 Top 5",
        "subtitle_zh": "30–79 岁标化高血压比例最低的国家/地区",
        "metric_label_zh": "患病率仅",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "心血管慢病",
        "takeaway_zh": "保持健康体重、限盐多蔬果与每周坚持规律有氧运动，有助于把血压长期维持在理想区间。",
    },
    {
        "code": "NCD_DIABETES_PREVALENCE_AGESTD",
        "slice": "top5_low",
        "title_zh": "全球成年人糖尿病患病率最低 Top 5",
        "subtitle_zh": "全球血糖代谢负担最轻的 5 个国家/地区",
        "metric_label_zh": "糖尿病率仅",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "血糖代谢",
        "takeaway_zh": "高纤维天然食物与高日常体力活动水平，在人群层面与较低的 2 型糖尿病患病率紧密相关。",
    },
    {
        "code": "SA_0000001688",
        "slice": "top5_low",
        "title_zh": "全球人均纯酒精消费最低 Top 5",
        "subtitle_zh": "15 岁以上人均年纯酒精摄入最低榜单",
        "metric_label_zh": "纯酒精/年",
        "unit": "L",
        "decimals": 2,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "饮酒风险",
        "takeaway_zh": "聚餐用无糖茶饮或气泡水替代酒精饮品，既能减轻肝脏负担也能显著改善夜间深睡质量。",
    },
    {
        "code": "NCD_BMI_MEAN",
        "slice": "top5_low",
        "title_zh": "全球成年人平均 BMI 最低 Top 5",
        "subtitle_zh": "WHO 标化人均 BMI 最低地区观察",
        "metric_label_zh": "平均BMI",
        "unit": "kg/m²",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "体重代谢",
        "takeaway_zh": "保持健康体态讲究营养充足且均衡，既要防肥胖也要避免过度节食导致的肌肉流失。",
    },
    {
        "code": "NCD_CHOL_MEANTOTALCHOL_A",
        "slice": "top5_low",
        "title_zh": "全球成年人总胆固醇均值最低 Top 5",
        "subtitle_zh": "哪些地区人群整体血脂水平最清淡？",
        "metric_label_zh": "总胆固醇",
        "unit": "mmol/L",
        "decimals": 2,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "血脂健康",
        "takeaway_zh": "以全谷物、豆类、蔬菜与适度鱼禽替代高饱和脂肪加工食品，对维持理想血脂至关重要。",
    },
    {
        "code": "GHED_OOPSCHE_SHA2011",
        "slice": "top5_high",
        "title_zh": "全球个人自费医疗占比最高 Top 5",
        "subtitle_zh": "哪些地区居民看病个人自费负担最重？",
        "metric_label_zh": "自费占比",
        "unit": "%",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "卫生经济",
        "takeaway_zh": "高自费负担会延迟居民的早期预防与体检意愿，也凸显出日常健康预防的高性价比。",
    },
    {
        "code": "NCD_PAA",
        "slice": "top5_low",
        "title_zh": "全球最爱运动国家 Top 5（标化不足率最低）",
        "subtitle_zh": "WHO 年龄标化体力活动达标率最高的地区",
        "metric_label_zh": "活动不足率",
        "unit": "%",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "运动代谢",
        "takeaway_zh": "把步行、骑车和家务融入每天的零碎时间，比周末突击高强度运动更容易长期坚持。",
    },

    # ---- Wave 4: 10-Year Change Trend Slices (10yr_change_top5 — 12 unique keys) ----
    {
        "code": "WHOSIS_000001",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年出生预期寿命增长最快 Top 5",
        "subtitle_zh": "过去十年哪些国家的人均寿命跃升最显著？",
        "metric_label_zh": "10年增幅",
        "unit": "岁",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "10年健康变迁",
        "takeaway_zh": "过去十年寿命跃升最快的国家，主要得益于妇幼保健改善、传染病防控与基础医疗普及。",
    },
    {
        "code": "WHOSIS_000002",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年健康预期寿命增长最快 Top 5",
        "subtitle_zh": "十年间“无失能健康年数”提升最快榜",
        "metric_label_zh": "10年增幅",
        "unit": "岁",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "10年健康变迁",
        "takeaway_zh": "健康预期寿命稳步增长表明，全球公共卫生投入正在转化为更多高质量的活跃生命年数。",
    },
    {
        "code": "NCD_HYP_CONTROL_A",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年高血压控制率提升最快 Top 5",
        "subtitle_zh": "哪些国家用十年把高血压管理做到了飞跃？",
        "metric_label_zh": "10年提升",
        "unit": "pp",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "10年健康变迁",
        "takeaway_zh": "基层血压筛查、规范化随访与低成本基本药物可及性，是实现控制率大幅跃升的共同经验。",
    },
    {
        "code": "NCD_BMI_30A",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年成年人肥胖率飙升最快 Top 5",
        "subtitle_zh": "十年间肥胖比例增幅最猛的警示区域",
        "metric_label_zh": "10年增幅",
        "unit": "pp",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "10年健康警示",
        "takeaway_zh": "饮食西化、含糖饮料普及与出行机动化在十年间迅速推高肥胖率，早关注腰围尤为重要。",
    },
    {
        "code": "NCD_DIABETES_PREVALENCE_AGESTD",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年糖尿病患病率上升最快 Top 5",
        "subtitle_zh": "过去十年全球血糖代谢压力加剧最快的地区",
        "metric_label_zh": "10年增幅",
        "unit": "pp",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": True,
        "category_zh": "10年健康警示",
        "takeaway_zh": "糖尿病年轻化与高发趋势提醒我们，定期筛查空腹血糖和糖化血红蛋白并保持运动刻不容缓。",
    },
    {
        "code": "M_Est_smk_curr_std",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年控烟降幅最大 Top 5",
        "subtitle_zh": "哪些国家在十年内把吸烟率压降得最明显？",
        "metric_label_zh": "10年降幅",
        "unit": "pp",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "10年控烟进步",
        "takeaway_zh": "室内全面禁烟、烟盒健康警示与戒烟支持相结合，已被证实能显著拉低人群吸烟率。",
    },
    {
        "code": "SA_0000001688",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年人均饮酒量降幅最大 Top 5",
        "subtitle_zh": "过去十年人均纯酒精消费下降最显著榜",
        "metric_label_zh": "10年变化",
        "unit": "L",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "10年健康变迁",
        "takeaway_zh": "减少日常饮酒正成为越来越多地区的健康新趋势，无酒精社交饮品也越来越普及。",
    },
    {
        "code": "NCDMORT3070",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年慢病早死率降幅最大 Top 5",
        "subtitle_zh": "十年间 30–70 岁慢病早死风险下降最快榜",
        "metric_label_zh": "10年降幅",
        "unit": "pp",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "10年健康变迁",
        "takeaway_zh": "心血管急救能力、控烟减盐与三高规范管理叠加，在十年维度就能挽救大量过早生命损失。",
    },
    {
        "code": "UHC_INDEX_REPORTED",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年全民健康覆盖（UHC）进步最快 Top 5",
        "subtitle_zh": "十年间基本医疗可及性提分最猛的国家",
        "metric_label_zh": "10年提分",
        "unit": "分",
        "decimals": 0,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "10年健康变迁",
        "takeaway_zh": "持续强化基层诊所、疫苗冷链与慢病保障体系，能让医疗服务覆盖在十年内跨上新台阶。",
    },
    {
        "code": "MDG_0000000001",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年婴儿死亡率降幅最大 Top 5",
        "subtitle_zh": "十年间围产期生命守护进步最显著的国家",
        "metric_label_zh": "10年降幅",
        "unit": "‰",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "10年妇幼进步",
        "takeaway_zh": "产检普及、住院分娩率提升与新生儿重症监护进步，持续改写全球婴儿生存曲线。",
    },
    {
        "code": "MDG_0000000020",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年结核病发病率降幅最大 Top 5",
        "subtitle_zh": "十年间结核防控成效最突出的国家/地区",
        "metric_label_zh": "10年变化",
        "unit": "例/10万",
        "decimals": 1,
        "sort_order": "asc",
        "is_caution_metric": False,
        "category_zh": "10年传染防控",
        "takeaway_zh": "早筛查、规范全程治疗与居住通风改善，是全球持续压降结核病负担的核心动力。",
    },
    {
        "code": "WSH_WATER_SAFELY_MANAGED",
        "slice": "10yr_change_top5",
        "title_zh": "近 10 年安全饮用水普及提速 Top 5",
        "subtitle_zh": "过去十年清洁饮用水覆盖提升最快地区",
        "metric_label_zh": "10年提速",
        "unit": "pp",
        "decimals": 1,
        "sort_order": "desc",
        "is_caution_metric": False,
        "category_zh": "10年环卫进步",
        "takeaway_zh": "安全饮水工程是最具长期复利的公共卫生投资，直接减少水媒传染病与儿童腹泻负担。",
    },
)

# Comprehensive ISO 3166-1 alpha-3 -> Chinese country/region name mapping for WHO GHO SpatialDim
ISO3_COUNTRY_ZH: dict[str, str] = {
    "AFG": "阿富汗", "ALB": "阿尔巴尼亚", "DZA": "阿尔及利亚", "AND": "安道尔", "AGO": "安哥拉",
    "ATG": "安提瓜和巴布达", "ARG": "阿根廷", "ARM": "亚美尼亚", "AUS": "澳大利亚", "AUT": "奥地利",
    "AZE": "阿塞拜疆", "BHS": "巴哈马", "BHR": "巴林", "BGD": "孟加拉国", "BRB": "巴巴多斯",
    "BLR": "白俄罗斯", "BEL": "比利时", "BLZ": "伯利兹", "BEN": "贝宁", "BTN": "不丹",
    "BOL": "玻利维亚", "BIH": "波黑", "BWA": "博茨瓦纳", "BRA": "巴西", "BRN": "文莱",
    "BGR": "保加利亚", "BFA": "布基纳法索", "BDI": "布隆迪", "CPV": "佛得角", "KHM": "柬埔寨",
    "CMR": "喀麦隆", "CAN": "加拿大", "CAF": "中非", "TCD": "乍得", "CHL": "智利",
    "CHN": "中国", "COL": "哥伦比亚", "COM": "科摩罗", "COG": "刚果(布)", "COD": "刚果(金)",
    "COK": "库克群岛", "CRI": "哥斯达黎加", "CIV": "科特迪瓦", "HRV": "克罗地亚", "CUB": "古巴",
    "CYP": "塞浦路斯", "CZE": "捷克", "DNK": "丹麦", "DJI": "吉布提", "DMA": "多米尼克",
    "DOM": "多米尼加", "ECU": "厄瓜多尔", "EGY": "埃及", "SLV": "萨尔瓦多", "GNQ": "赤道几内亚",
    "ERI": "厄立特里亚", "EST": "爱沙尼亚", "SWZ": "斯威士兰", "ETH": "埃塞俄比亚", "FJI": "斐济",
    "FIN": "芬兰", "FRA": "法国", "GAB": "加蓬", "GMB": "冈比亚", "GEO": "格鲁吉亚",
    "DEU": "德国", "GHA": "加纳", "GRC": "希腊", "GRD": "格林纳达", "GTM": "危地马拉",
    "GIN": "几内亚", "GNB": "几内亚比绍", "GUY": "圭亚那", "HTI": "海地", "HND": "洪都拉斯",
    "HUN": "匈牙利", "ISL": "冰岛", "IND": "印度", "IDN": "印度尼西亚", "IRN": "伊朗",
    "IRQ": "伊拉克", "IRL": "爱尔兰", "ISR": "以色列", "ITA": "意大利", "JAM": "牙买加",
    "JPN": "日本", "JOR": "约旦", "KAZ": "哈萨克斯坦", "KEN": "肯尼亚", "KIR": "基里巴斯",
    "PRK": "朝鲜", "KOR": "韩国", "KWT": "科威特", "KGZ": "吉尔吉斯斯坦", "LAO": "老挝",
    "LVA": "拉脱维亚", "LBN": "黎巴嫩", "LSO": "莱索托", "LBR": "利比里亚", "LBY": "利比亚",
    "LTU": "立陶宛", "LUX": "卢森堡", "MDG": "马达加斯加", "MWI": "马拉维", "MYS": "马来西亚",
    "MDV": "马尔代夫", "MLI": "马里", "MLT": "马耳他", "MHL": "马绍尔群岛", "MRT": "毛里塔尼亚",
    "MUS": "毛里求斯", "MEX": "墨西哥", "FSM": "密克罗尼西亚", "MDA": "摩尔多瓦", "MCO": "摩纳哥",
    "MNG": "蒙古", "MNE": "黑山", "MAR": "摩洛哥", "MOZ": "莫桑比克", "MMR": "缅甸",
    "NAM": "纳米比亚", "NRU": "瑙鲁", "NPL": "尼泊尔", "NLD": "荷兰", "NZL": "新西兰",
    "NIC": "尼加拉瓜", "NER": "尼日尔", "NGA": "尼日利亚", "NIU": "纽埃", "MKD": "北马其顿",
    "NOR": "挪威", "OMN": "阿曼", "PAK": "巴基斯坦", "PLW": "帕劳", "PAN": "巴拿马",
    "PNG": "巴布亚新几内亚", "PRY": "巴拉圭", "PER": "秘鲁", "PHL": "菲律宾", "POL": "波兰",
    "PRT": "葡萄牙", "QAT": "卡塔尔", "ROU": "罗马尼亚", "RUS": "俄罗斯", "RWA": "卢旺达",
    "KNA": "圣基茨和尼维斯", "LCA": "圣卢西亚", "VCT": "圣文森特和格林纳丁斯", "WSM": "萨摩亚",
    "SMR": "圣马力诺", "STP": "圣多美和普林西比", "SAU": "沙特阿拉伯", "SEN": "塞内加尔",
    "SRB": "塞尔维亚", "SYC": "塞舌尔", "SLE": "塞拉利昂", "SGP": "新加坡", "SVK": "斯洛伐克",
    "SVN": "斯洛文尼亚", "SLB": "所罗门群岛", "SOM": "索马里", "ZAF": "南非", "SSD": "南苏丹",
    "ESP": "西班牙", "LKA": "斯里兰卡", "SDN": "苏丹", "SUR": "苏里南", "SWE": "瑞典",
    "CHE": "瑞士", "SYR": "叙利亚", "TJK": "塔吉克斯坦", "TZA": "坦桑尼亚", "THA": "泰国",
    "TLS": "东帝汶", "TGO": "多哥", "TON": "汤加", "TTO": "特立尼达和多巴哥", "TUN": "突尼斯",
    "TUR": "土耳其", "TKM": "土库曼斯坦", "TUV": "图瓦卢", "UGA": "乌干达", "UKR": "乌克兰",
    "ARE": "阿联酋", "GBR": "英国", "USA": "美国", "URY": "乌拉圭", "UZB": "乌兹别克斯坦",
    "VUT": "瓦努阿图", "VEN": "委内瑞拉", "VNM": "越南", "YEM": "也门", "ZMB": "赞比亚",
    "ZWE": "津巴布韦", "HKG": "中国香港", "MAC": "中国澳门", "TWN": "中国台湾", "PSE": "巴勒斯坦",
    "PRI": "波多黎各", "ASM": "美属萨摩亚", "BMU": "百慕大", "GRL": "格陵兰", "LIE": "列支敦士登",
}

# ---------------------------------------------------------------------------
# Friday Europe PMC Constants & Quality Filters
# ---------------------------------------------------------------------------

TOP_JOURNAL_ALIASES: dict[str, str] = {
    "lancet": "The Lancet",
    "the lancet": "The Lancet",
    "lancet (london, england)": "The Lancet",
    "bmj": "BMJ",
    "bmj (clinical research ed.)": "BMJ",
    "the bmj": "BMJ",
    "jama": "JAMA",
    "nejm": "NEJM",
    "n engl j med": "NEJM",
    "new england journal of medicine": "NEJM",
    "the new england journal of medicine": "NEJM",
    "nat med": "Nature Medicine",
    "nature medicine": "Nature Medicine",
}

EUROPE_PMC_QUERY = (
    '(JOURNAL:"Lancet" OR JOURNAL:"BMJ" OR JOURNAL:"JAMA" '
    'OR JOURNAL:"N Engl J Med" OR JOURNAL:"Nature Medicine" OR JOURNAL:"Nat Med") '
    "AND (sleep OR diet OR exercise OR nutrition OR longevity OR hypertension OR cardiovascular OR diabetes) "
    "AND HAS_ABSTRACT:Y "
    'AND NOT (PUB_TYPE:"Letter" OR PUB_TYPE:"Comment" OR PUB_TYPE:"Editorial" '
    'OR PUB_TYPE:"Published Erratum" OR PUB_TYPE:"Erratum" OR PUB_TYPE:"Correction" '
    'OR PUB_TYPE:"News" OR PUB_TYPE:"Retracted Publication")'
)

EPMC_EXCLUDED_PUB_TYPES: frozenset[str] = frozenset(
    {
        "letter",
        "comment",
        "commentary",
        "editorial",
        "erratum",
        "published erratum",
        "correction",
        "corrigendum",
        "retraction",
        "retracted publication",
        "retraction of publication",
        "news",
        "correspondence",
        "biography",
        "interview",
        "book review",
        "obituary",
        "personal narrative",
        "congress",
        "lecture",
        "patient education handout",
        "clinical conference",
        "in brief",
        "expression of concern",
        "newspaper article",
    }
)

EPMC_PREFERRED_STUDY_PUB_TYPES: frozenset[str] = frozenset(
    {
        "randomized controlled trial",
        "clinical trial",
        "clinical study",
        "meta-analysis",
        "systematic review",
        "observational study",
        "multicenter study",
        "comparative study",
        "controlled clinical trial",
        "pragmatic clinical trial",
        "research-article",
    }
)

_EPMC_NOISE_TITLE_RE = re.compile(
    r"^\s*(?:correction|erratum|corrigendum|retraction|letter(?:\s+to|\s*:)?|comment(?:ary)?\s*:|"
    r"editorial\s*:|reply\s*:|author\s+reply|correspondence|response\s+to|in\s+brief|this\s+week|"
    r"world\s+report|obituary|book\s+review|perspective\s*:|viewpoint\s*:|expression\s+of\s+concern)\b",
    re.IGNORECASE,
)

_EPMC_ERRATUM_ABSTRACT_RE = re.compile(
    r"^\s*(?:this\s+corrects\s+the\s+article|an\s+error\s+occurred|in\s+the\s+(?:original|published)\s+article.*(?:misspelled|incorrect|error)|erratum\s+for)\b",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Sunday ODPHP MyHealthfinder v4 Filtering & Curated Catalog (>= 55 topics)
# ---------------------------------------------------------------------------

# Explicit topic IDs excluded from Chinese general-public health Shorts:
# US insurance/Medicare/ACA navigation, relationship/domestic violence hotlines,
# US drug-misuse hotlines, STI/HIV/birth-control/sex-ed, US pediatric well-child clinic visits,
# and prescription-drug (aspirin) individual clinical decisions.
ODPHP_EXCLUDED_TOPIC_IDS: frozenset[str] = frozenset(
    {
        "350",    # Chlamydia and Gonorrhea
        "510",    # US Well-Baby Visit (0-11m)
        "512",    # US Well-Child Visit (1-4y)
        "527",    # US Well-Child Visit (5-10y)
        "528",    # US Well-Child Visit (11-14y)
        "529",    # US Teen Visit (15-17y)
        "531",    # Generic US "Get Screened" hub
        "552",    # US health care / insurance navigation
        "30535",  # Tobacco, alcohol, and drugs (drug abuse)
        "30537",  # Relationship Violence (domestic violence hotline)
        "30538",  # Choose the Right Birth Control
        "30542",  # Talk to Kids About Sex
        "30544",  # Taking Aspirin to Prevent Heart Disease (Rx decision)
        "30562",  # Preventing STIs
        "30564",  # Get Tested for HIV
        "30567",  # US Medicare Wellness Visit
        "30589",  # US Insurance Choosing a Doctor
        "30612",  # Syphilis testing
        "30613",  # HIV testing questions
        "30614",  # STI testing conversation starters
        "30760",  # US clinic companion workflow
        "33303",  # Drug Misuse and Substance Use Disorder
        "33304",  # Drug Misuse Conversation Starters
        "34799",  # US ACA Find and Access Preventive Services
    }
)

ODPHP_EXCLUDED_TITLE_RE = re.compile(
    r"(?:"
    r"\bmedicare\b|\bmedicaid\b|health\s+insurance|affordable\s+care|"
    r"find\s+and\s+access\s+preventive\s+services|choosing\s+a\s+doctor|"
    r"take\s+charge\s+of\s+your\s+health\s+care|visit\s+to\s+the\s+doctor\s*\(ages|"
    r"relationship\s+violence|domestic\s+violence|intimate\s+partner\s+violence|"
    r"sexual\s+assault|abuse\s+hotline|\bhotline\b|"
    r"drug\s+misuse|substance\s+use\s+disorder|\bopioid\b|"
    r"chlamydia|gonorrhea|syphilis|\bhiv\b|\bstis?\b|"
    r"birth\s+control|about\s+sex\s+and|taking\s+aspirin"
    r")",
    re.IGNORECASE,
)

# 66 live-verified universal preventive/screening/lifestyle MyHealthfinder v4 topics (>= 55 required!)
ODPHP_PRIORITY_TOPICS: dict[str, dict[str, str]] = {
    "25": {"title_zh": "守护心血管健康清单", "category_zh": "心血管预防"},
    "533": {"title_zh": "定期血压监测指南", "category_zh": "血压管理"},
    "537": {"title_zh": "血脂与胆固醇筛查清单", "category_zh": "血脂体检"},
    "538": {"title_zh": "结直肠癌早筛核心清单", "category_zh": "早癌筛查"},
    "30533": {"title_zh": "科学睡眠与作息清单", "category_zh": "睡眠健康"},
    "30536": {"title_zh": "2 型糖尿病预防清单", "category_zh": "血糖预防"},
    "30547": {"title_zh": "每周科学运动行动清单", "category_zh": "运动健康"},
    "30539": {"title_zh": "循证日常健康饮食清单", "category_zh": "营养饮食"},
    "30559": {"title_zh": "日常科学减盐控钠清单", "category_zh": "减盐控钠"},
    "534": {"title_zh": "骨密度检测与护骨清单", "category_zh": "骨骼体检"},
    "30530": {"title_zh": "每日科学补钙指南", "category_zh": "骨骼营养"},
    "30560": {"title_zh": "科学压力管理实用清单", "category_zh": "心理减压"},
    "30561": {"title_zh": "降低脑卒中风险行动清单", "category_zh": "心脑预防"},
    "30551": {"title_zh": "科学维持健康体重清单", "category_zh": "体重管理"},
    "30546": {"title_zh": "安全合理用药核对清单", "category_zh": "用药安全"},
    "30532": {"title_zh": "科学防晒与皮肤防护清单", "category_zh": "皮肤防护"},
    "30543": {"title_zh": "日常预防腰背疼痛清单", "category_zh": "脊柱养护"},
    "30558": {"title_zh": "控制酒精摄入健康清单", "category_zh": "限酒指南"},
    "30610": {"title_zh": "循证戒烟行动清单", "category_zh": "烟草防控"},
    "329": {"title_zh": "中老年预防跌倒清单", "category_zh": "居家安全"},
    "514": {"title_zh": "乳腺癌定期筛查清单", "category_zh": "早癌筛查"},
    "536": {"title_zh": "宫颈癌定期筛查清单", "category_zh": "早癌筛查"},
    "551": {"title_zh": "季节性流感防护清单", "category_zh": "疫苗防护"},
    "542": {"title_zh": "50 岁以上成人疫苗清单", "category_zh": "成人疫苗"},
    "543": {"title_zh": "19–49 岁成人疫苗清单", "category_zh": "成人疫苗"},
    "540": {"title_zh": "情绪健康与抑郁筛查清单", "category_zh": "心理健康"},
    "30531": {"title_zh": "中老年主动健康防护清单", "category_zh": "银发健康"},
    "30540": {"title_zh": "女性年度体检必查清单", "category_zh": "女性体检"},
    "30541": {"title_zh": "男性主动健康体检清单", "category_zh": "男性体检"},
    "30592": {"title_zh": "肺癌早筛就诊提问清单", "category_zh": "早癌筛查"},
    "30595": {"title_zh": "预防骨质疏松体检清单", "category_zh": "骨骼体检"},
    "30602": {"title_zh": "护心健康食材采购清单", "category_zh": "营养饮食"},
    "30599": {"title_zh": "低钠食材采购核对清单", "category_zh": "减盐控钠"},
    "30607": {"title_zh": "高钙食材日常采购清单", "category_zh": "骨骼营养"},
    "30565": {"title_zh": "乙肝筛查与疫苗防护清单", "category_zh": "肝脏防护"},
    "327": {"title_zh": "科学补充叶酸行动清单", "category_zh": "营养补充"},
    "530": {"title_zh": "儿童口腔护齿行动清单", "category_zh": "儿童口腔"},
    "532": {"title_zh": "腹主动脉瘤超声筛查清单", "category_zh": "血管筛查"},
    "539": {"title_zh": "青少年情绪健康关注清单", "category_zh": "青少心理"},
    "541": {"title_zh": "儿童视力定期筛查清单", "category_zh": "视力保护"},
    "544": {"title_zh": "青少年 HPV 疫苗防护清单", "category_zh": "疫苗防护"},
    "546": {"title_zh": "儿童免疫接种核对清单", "category_zh": "儿童疫苗"},
    "547": {"title_zh": "家族肿瘤史早筛沟通清单", "category_zh": "早癌筛查"},
    "549": {"title_zh": "学龄前与青少年疫苗清单", "category_zh": "免疫预防"},
    "553": {"title_zh": "肠癌筛查就诊提问清单", "category_zh": "早癌筛查"},
    "30534": {"title_zh": "家庭照护者身心减压清单", "category_zh": "心理减压"},
    "30545": {"title_zh": "就医期间预防感染清单", "category_zh": "就医防护"},
    "30548": {"title_zh": "科学孕期保健行动清单", "category_zh": "母婴健康"},
    "30549": {"title_zh": "新生儿疾病筛查核对清单", "category_zh": "母婴健康"},
    "30550": {"title_zh": "科学母乳喂养实用清单", "category_zh": "母婴健康"},
    "30566": {"title_zh": "儿童健康体重养成清单", "category_zh": "儿童健康"},
    "30574": {"title_zh": "妊娠糖尿病筛查提问清单", "category_zh": "孕期体检"},
    "30575": {"title_zh": "丙肝筛查就诊提问清单", "category_zh": "肝脏防护"},
    "30582": {"title_zh": "哺乳期均衡饮食要点清单", "category_zh": "母婴营养"},
    "30583": {"title_zh": "孕期均衡饮食实用清单", "category_zh": "母婴营养"},
    "30584": {"title_zh": "遗传肿瘤风险评估提问清单", "category_zh": "早癌筛查"},
    "30590": {"title_zh": "前列腺癌筛查沟通清单", "category_zh": "男性体检"},
    "30591": {"title_zh": "中老年口腔养护实用清单", "category_zh": "口腔健康"},
    "30593": {"title_zh": "乳腺钼靶检查提问清单", "category_zh": "早癌筛查"},
    "30597": {"title_zh": "陪伴家人动起来行动清单", "category_zh": "运动健康"},
    "30600": {"title_zh": "孕期子痫前期预防清单", "category_zh": "孕期体检"},
    "30601": {"title_zh": "控糖防糖尿病就诊清单", "category_zh": "血糖预防"},
    "30608": {"title_zh": "儿童健康零食搭配清单", "category_zh": "儿童营养"},
    "30609": {"title_zh": "潜伏结核筛查沟通清单", "category_zh": "传染预防"},
    "30615": {"title_zh": "科学减重就诊提问清单", "category_zh": "体重管理"},
    "30616": {"title_zh": "银发族安全运动实用清单", "category_zh": "银发运动"},
    "30617": {"title_zh": "孕期科学适度运动清单", "category_zh": "孕期运动"},
    "30618": {"title_zh": "残障人士适配运动清单", "category_zh": "康复运动"},
    "34321": {"title_zh": "儿童焦虑情绪早筛清单", "category_zh": "青少心理"},
    "34692": {"title_zh": "焦虑情绪科学应对清单", "category_zh": "心理健康"},
}

_HTML_BREAK_RE = re.compile(r"(?i)<\s*(?:br\s*/?|/?p|/?div|/?li|/?h[1-6])\b[^>]*>")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LI_RE = re.compile(r"<li[^>]*>(.*?)</li>", re.IGNORECASE | re.DOTALL)
_H4_RE = re.compile(r"<h[2-5][^>]*>(.*?)</h[2-5]>", re.IGNORECASE | re.DOTALL)
_P_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


class ComplianceError(ValueError):
    """Raised when medical compliance or mandatory source-attribution gates fail closed."""


# ---------------------------------------------------------------------------
# Text & schedule helpers
# ---------------------------------------------------------------------------

def _clean_text(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    text = html.unescape(raw)
    text = text.replace("\u202f", " ").replace("\xa0", " ").replace("\u200b", "")
    text = _HTML_TAG_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _truncate(text: str, max_chars: int) -> str:
    cleaned = _clean_text(text)
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[: max_chars - 1]
    if " " in cut and not _has_cjk(cut):
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.，；：、-") + "…"


def _parse_finite_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def resolve_toronto_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(CHANNEL_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=CHANNEL_TZ)
    return now.astimezone(CHANNEL_TZ)


def is_scheduled_weekday(isoweekday: int) -> bool:
    """Return True strictly on Mon (1), Wed (3), Fri (5), Sun (7)."""
    return int(isoweekday) in SCHEDULED_ISO_WEEKDAYS


def resolve_slot(
    slot_arg: str = "auto",
    *,
    now: datetime | None = None,
    strict_schedule: bool = False,
) -> str:
    """Resolve CLI ``--slot`` (``auto|mon|wed|fri|sun``) using America/Toronto weekday."""
    cleaned = (slot_arg or "auto").strip().lower()
    if cleaned in VALID_SLOTS:
        return cleaned
    if cleaned != "auto":
        raise ValueError(f"Unsupported slot {slot_arg!r}; expected auto|mon|wed|fri|sun")

    current = resolve_toronto_now(now)
    dow = current.isoweekday()
    if dow in WEEKDAY_TO_SLOT:
        return WEEKDAY_TO_SLOT[dow]
    if strict_schedule:
        raise ValueError(
            f"Off-schedule weekday in America/Toronto (isoweekday={dow}); "
            "health-planet runs Mon(1)/Wed(3)/Fri(5)/Sun(7) only"
        )
    fallback = OFFDAY_FALLBACK_SLOT[dow]
    print(
        f"WARNING: America/Toronto isoweekday={dow} is an off-schedule day for health-planet; "
        f"falling back to nearest prior slot '{fallback}'.",
        file=sys.stderr,
        flush=True,
    )
    return fallback


def format_numeric(
    value: float,
    unit: str,
    decimals: int = 1,
    *,
    signed: bool = False,
) -> str:
    sign = ""
    if signed:
        if value > 0:
            sign = "+"
        elif value < 0:
            sign = "-"
        abs_val = abs(value)
    else:
        abs_val = value

    if decimals <= 0:
        num = f"{round(abs_val):,}"
    else:
        num = f"{abs_val:,.{decimals}f}".rstrip("0").rstrip(".")
        if "." not in num and decimals == 1 and unit in {"岁", "年", "%", "L", "g", "pp"}:
            num = f"{abs_val:,.1f}"

    if unit in {"%", "‰"}:
        return f"{sign}{num}{unit}"
    return f"{sign}{num} {unit}"


# ---------------------------------------------------------------------------
# Fail-closed Medical Compliance Gate
# ---------------------------------------------------------------------------

def find_banned_medical_terms(
    obj: Any,
    *,
    banned_terms: tuple[str, ...] = BANNED_MEDICAL_TERMS,
    _path: str = "root",
) -> list[tuple[str, str]]:
    """Recursively scan all string values in ``obj`` for prohibited medical efficacy terms."""
    hits: list[tuple[str, str]] = []
    if isinstance(obj, str):
        lowered = obj.lower()
        exempt = EXACT_SAFETY_PHRASES.get(lowered.strip().rstrip("。."), ())
        for term in banned_terms:
            if term not in exempt and term.lower() in lowered:
                hits.append((_path, term))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            # Skip internal metadata keys that do not carry user-facing copy
            if k in {"banned_terms_checked", "errors"}:
                continue
            hits.extend(find_banned_medical_terms(v, banned_terms=banned_terms, _path=f"{_path}.{k}"))
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            hits.extend(find_banned_medical_terms(item, banned_terms=banned_terms, _path=f"{_path}[{idx}]"))
    return hits


def assert_localized_copy_compliant(
    localized_obj: Any,
    *,
    context: str,
    banned_terms: tuple[str, ...] = BANNED_MEDICAL_TERMS,
) -> None:
    """Fail-closed post-translation compliance check for any LLM/localized copy."""
    hits = find_banned_medical_terms(localized_obj, banned_terms=banned_terms, _path=context)
    if hits:
        formatted = ", ".join(f"{path}={term!r}" for path, term in hits[:5])
        raise ComplianceError(
            f"Fail-closed: post-translation medical banned term(s) detected in {context}: {formatted}"
        )


def validate_medical_compliance(
    payload: dict[str, Any],
    *,
    banned_terms: tuple[str, ...] = BANNED_MEDICAL_TERMS,
) -> dict[str, Any]:
    """Fail-closed medical compliance and source-attribution validator.

    Enforces:
    1. Non-empty ``source_name`` and ``source_ref``.
    2. Exact fixed medical disclaimer ``MEDICAL_DISCLAIMER``.
    3. Zero banned medical absolute-cure / anti-medication terms across all visible copy.
    4. Slot-specific structural completeness.
    """
    if not isinstance(payload, dict):
        raise ComplianceError("Payload must be a JSON object")

    source_name = _clean_text(payload.get("source_name"))
    source_ref = _clean_text(payload.get("source_ref"))
    if not source_name:
        raise ComplianceError("Fail-closed: missing required non-empty 'source_name'")
    if not source_ref:
        raise ComplianceError("Fail-closed: missing required non-empty 'source_ref'")

    disclaimer = _clean_text(payload.get("disclaimer"))
    if MEDICAL_DISCLAIMER not in disclaimer:
        raise ComplianceError(
            f"Fail-closed: missing mandatory medical disclaimer {MEDICAL_DISCLAIMER!r}"
        )

    slot = str(payload.get("slot") or "").strip().lower()
    if slot not in VALID_SLOTS:
        raise ComplianceError(f"Fail-closed: invalid slot {slot!r}")

    if not _clean_text(payload.get("title_zh")):
        raise ComplianceError("Fail-closed: missing required non-empty 'title_zh'")
    if not _clean_text(payload.get("history_id")):
        raise ComplianceError("Fail-closed: missing required non-empty 'history_id'")

    kind = str(payload.get("kind") or "").strip()
    if kind in {"who_global_rank", "usda_nutrition_rank"}:
        items = payload.get("ranking_items")
        if not isinstance(items, list) or len(items) != 5:
            raise ComplianceError(
                f"Fail-closed: {kind} requires exactly 5 ranked items, got {len(items) if isinstance(items, list) else 0}"
            )
        for idx, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                raise ComplianceError(f"Fail-closed: ranking item #{idx} is not an object")
            if not _clean_text(item.get("label_zh")):
                raise ComplianceError(f"Fail-closed: ranking item #{idx} missing label_zh")
            if _parse_finite_float(item.get("value")) is None:
                raise ComplianceError(f"Fail-closed: ranking item #{idx} missing finite numeric value")
            if not _clean_text(item.get("value_label")):
                raise ComplianceError(f"Fail-closed: ranking item #{idx} missing value_label")
    elif kind == "epmc_research_digest":
        study = payload.get("study")
        if not isinstance(study, dict):
            raise ComplianceError("Fail-closed: epmc_research_digest missing 'study' object")
        for req in ("pmid", "journal", "pub_year", "paper_title", "summary_zh"):
            if not _clean_text(str(study.get(req) or "")):
                raise ComplianceError(f"Fail-closed: study missing required field '{req}'")
        points = study.get("key_points")
        if not isinstance(points, list) or len(points) < 2:
            raise ComplianceError("Fail-closed: study requires at least 2 key_points")
    elif kind == "odphp_prevention_checklist":
        checklist = payload.get("checklist")
        if not isinstance(checklist, dict):
            raise ComplianceError("Fail-closed: odphp_prevention_checklist missing 'checklist' object")
        if not _clean_text(str(checklist.get("topic_id") or "")):
            raise ComplianceError("Fail-closed: checklist missing topic_id")
        actions = checklist.get("actions")
        if not isinstance(actions, list) or len(actions) != 3:
            raise ComplianceError(
                f"Fail-closed: checklist requires exactly 3 actions, got {len(actions) if isinstance(actions, list) else 0}"
            )
        for idx, act in enumerate(actions, start=1):
            if not isinstance(act, dict) or not _clean_text(act.get("headline")) or not _clean_text(act.get("detail")):
                raise ComplianceError(f"Fail-closed: checklist action #{idx} missing headline or detail")
    else:
        raise ComplianceError(f"Fail-closed: unsupported payload kind {kind!r}")

    banned_hits = find_banned_medical_terms(payload, banned_terms=banned_terms)
    if banned_hits:
        formatted = ", ".join(f"{path}={term!r}" for path, term in banned_hits[:5])
        raise ComplianceError(f"Fail-closed: medical banned term(s) detected: {formatted}")

    return {
        "status": "pass",
        "source_verified": True,
        "disclaimer_present": True,
        "banned_terms_checked": len(banned_terms),
        "banned_hits": 0,
    }


# ---------------------------------------------------------------------------
# Optional OpenAI-compatible LLM Chinese Localization (shared by Fri & Sun)
# ---------------------------------------------------------------------------

def _resolve_llm_config() -> dict[str, str] | None:
    """Resolve repo's optional OpenAI-compatible LLM env vars (zero calls when unset)."""
    if (
        os.environ.get("DISABLE_LLM_SUMMARIES", "").strip().lower() in {"1", "true", "yes"}
        or os.environ.get("DISABLE_LLM", "").strip().lower() in {"1", "true", "yes"}
    ):
        return None

    api_key = (
        os.environ.get("LLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    ).strip()
    if not api_key:
        return None

    base_url = (
        os.environ.get("LLM_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or "https://api.openai.com/v1"
    ).strip().rstrip("/")
    model = (os.environ.get("LLM_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini").strip()
    return {"api_key": api_key, "base_url": base_url, "model": model}


def _strip_json_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _call_optional_llm_json(
    system_prompt: str,
    user_payload: dict[str, Any],
    *,
    timeout: float = DEFAULT_LLM_TIMEOUT,
) -> dict[str, Any] | None:
    """Call optional OpenAI-compatible chat/completions returning parsed JSON object."""
    cfg = _resolve_llm_config()
    if cfg is None:
        return None

    body = {
        "model": cfg["model"],
        "temperature": 0.25,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
    }
    response = http_utils.post_json(
        f"{cfg['base_url']}/chat/completions",
        headers={"Authorization": f"Bearer {cfg['api_key']}"},
        json_body=body,
        timeout=timeout,
        max_attempts=2,
        user_agent=HEALTH_PLANET_USER_AGENT,
    )
    content = (
        ((response or {}).get("choices") or [{}])[0]
        .get("message", {})
        .get("content", "")
    )
    parsed = json.loads(_strip_json_fences(str(content)))
    return parsed if isinstance(parsed, dict) else None


# ---------------------------------------------------------------------------
# HistoryStore integration (retained evidence at history/health-planet.json)
# ---------------------------------------------------------------------------

def load_history(
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Load permanent cross-day deduplication history from ``history/health-planet.json``."""
    if history_file is not None:
        if not history_file.is_file():
            return {
                "version": history_store.SCHEMA_VERSION,
                "channel": CHANNEL_SLUG,
                "updated_at": None,
                "entries": {},
            }
        raw = json.loads(history_file.read_text(encoding="utf-8"))
        return history_store._normalize_history(raw, CHANNEL_SLUG)

    active_store = store or history_store.HistoryStore(CHANNEL_SLUG, ttl_days=None)
    return active_store.load(now=now, prune=False)


def seen_history_ids(history_data: dict[str, Any] | None) -> set[str]:
    if not isinstance(history_data, dict):
        return set()
    entries = history_data.get("entries")
    if not isinstance(entries, dict):
        return set()
    return {str(k).strip() for k in entries.keys() if str(k).strip()}


def evidence_words(text: str) -> list[str]:
    """Compare underlying source terms, never dates, translated copy or punctuation."""
    words = set(re.findall(r"[a-z0-9]+", text.casefold()))
    return sorted(hashlib.sha256(w.encode()).hexdigest()[:16] for w in words)


def evidence(payload: dict[str, Any]) -> dict:
    if payload.get("ranking_items"):
        return {"values": {str(x["code"]): x["value"] for x in payload["ranking_items"]}}
    return {"terms": payload.get("source_terms", [])}


def cooled(entry: dict, day: str) -> bool:
    try:
        return (date.fromisoformat(day) - date.fromisoformat(entry["date_toronto"])).days >= 365
    except (KeyError, TypeError, ValueError):
        return False


def materially_changed(before: dict, after: dict) -> bool:
    old, new = before.get("values"), after.get("values")
    if old and new:
        # Ignore ordering and small corrections. Two new leaders or a 5% change.
        return len(new.keys() - old.keys()) >= 2 or any(
            old[k] != new[k] and abs(new[k] - old[k]) >= .05 * abs(old[k])
            for k in old.keys() & new.keys()
        )
    left, right = set(before.get("terms", [])), set(after.get("terms", []))
    return bool(left and right and len(left ^ right) >= max(5, .2 * len(left | right)))


def eligible(entries: dict, key: str, day: str, candidate: dict) -> bool:
    if key not in entries:
        return True
    previous = entries[key]
    return cooled(previous, day) and materially_changed(
        previous.get("meta", {}).get("evidence", {}), candidate)


def build_history_record_spec(payload: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """Return ``(item_id, meta, commit_message)`` for permanent health-planet history."""
    item_id = _clean_text(payload.get("history_id"))
    if not item_id:
        raise ValueError("Cannot record history without non-empty history_id")

    meta: dict[str, Any] = {
        "slot": payload.get("slot"),
        "kind": payload.get("kind"),
        "market_date": payload.get("market_date"),
        "title_zh": payload.get("title_zh"),
        "source_name": payload.get("source_name"),
        "source_ref": payload.get("source_ref"),
    }
    meta["evidence"] = evidence(payload)
    if isinstance(payload.get("usda_meta"), dict):
        um = payload["usda_meta"]
        meta["nutrient_number"] = um.get("nutrient_number")
        meta["food_group"] = um.get("food_group")
        meta["subtype"] = um.get("subtype")
        top5_ids = [
            int(x["fdc_id"])
            for x in (payload.get("ranking_items") or [])[:5]
            if isinstance(x, dict) and x.get("fdc_id") is not None
        ]
        if not top5_ids and isinstance(um.get("fdc_ids"), list):
            top5_ids = [int(fid) for fid in um["fdc_ids"][:5] if isinstance(fid, int)]
        if top5_ids:
            meta["top5_fdc_ids"] = top5_ids
    if isinstance(payload.get("who_meta"), dict):
        wm = payload["who_meta"]
        meta["indicator_code"] = wm.get("indicator_code")
        meta["slice"] = wm.get("slice")
        meta["topic_key"] = wm.get("topic_key")

    commit_msg = f"Record health-planet ({payload.get('slot')}) item {item_id} for {payload.get('market_date')}"
    return item_id, meta, commit_msg


def build_compact_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Build compact 14-day snapshot payload for ``snapshots/health-planet.json``."""
    raw_items = payload.get("items") or payload.get("rows") or []
    compact_items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for item in raw_items[:5]:
            if isinstance(item, dict):
                compact_items.append(
                    {
                        "label": item.get("name_zh") or item.get("label") or item.get("title"),
                        "value": item.get("value_label") or item.get("value"),
                    }
                )
    return {
        "market_date": str(payload.get("market_date") or ""),
        "slot": payload.get("slot"),
        "kind": payload.get("kind"),
        "history_id": payload.get("history_id"),
        "title_zh": payload.get("title_zh"),
        "source_name": payload.get("source_name"),
        "source_ref": payload.get("source_ref"),
        "items": compact_items,
    }


def stage_pending_records(
    payload: dict[str, Any],
    output_dir: Path,
) -> tuple[Path, Path]:
    """Stage Stage-1 pending_history.json and pending_snapshot.json locally without remote writes."""
    item_id, meta, commit_msg = build_history_record_spec(payload)
    market_date = str(payload.get("market_date") or "")
    pending_history_path = history_store.stage_pending_history(
        output_dir / "pending_history.json",
        channel=CHANNEL_SLUG,
        item_ids=[item_id],
        meta=meta,
        permanent=True,
        ttl_days=None,
        market_date=market_date,
        message=commit_msg,
    )
    pending_snapshot_path = history_store.stage_pending_snapshot(
        output_dir / "pending_snapshot.json",
        channel=CHANNEL_SLUG,
        snapshot=build_compact_snapshot(payload),
        market_date=market_date,
        message=f"Record health-planet snapshot for {market_date}",
    )
    return pending_history_path, pending_snapshot_path


def record_history_item(
    payload: dict[str, Any],
    *,
    history_file: Path | None = None,
    store: history_store.HistoryStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Permanently record published item ID into ``history/health-planet.json``."""
    item_id, meta, commit_msg = build_history_record_spec(payload)
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    timestamp = ref_now.isoformat(timespec="seconds")
    day_str = history_store.toronto_date_str(ref_now)

    if history_file is not None:
        existing = load_history(history_file=history_file, now=ref_now)
        existing["entries"][item_id] = {
            "recorded_at": timestamp,
            "date_toronto": day_str,
            "permanent": True,
            "meta": meta,
        }
        existing["updated_at"] = timestamp
        history_file.parent.mkdir(parents=True, exist_ok=True)
        history_file.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return existing

    raise ValueError("Local history_file required. For publication use stage_pending_records and commit_after_upload.")


# ---------------------------------------------------------------------------
# Slot 1: Monday — WHO GHO OData API (keyless, 80+ unique <CODE>:<slice> keys)
# ---------------------------------------------------------------------------

def who_topic_key(cfg: dict[str, Any]) -> str:
    """Return canonical ``<INDICATOR_CODE>:<slice>`` unique topic key for a WHO entry."""
    code = str(cfg["code"]).strip()
    slice_name = str(cfg.get("slice") or ("top5_low" if cfg.get("sort_order") == "asc" else "top5_high")).strip()
    if slice_name not in WHO_VALID_SLICES:
        raise ValueError(f"Unsupported WHO slice {slice_name!r} for {code}")
    return f"{code}:{slice_name}"


def who_history_id(cfg: dict[str, Any]) -> str:
    """Return permanent HistoryStore key ``who:<INDICATOR_CODE>:<slice>``."""
    return f"who:{who_topic_key(cfg)}"


def _is_who_topic_seen(cfg: dict[str, Any], seen_ids: set[str]) -> bool:
    key = who_topic_key(cfg)
    if f"who:{key}" in seen_ids or key in seen_ids:
        return True
    # Backward compatibility with historical ``who:<INDICATOR_CODE>`` entries
    if cfg.get("is_legacy_primary") and f"who:{cfg['code']}" in seen_ids:
        return True
    return False


def fetch_who_indicator_rows(indicator_code: str, *, timeout: float = 30.0) -> list[dict[str, Any]]:
    """Fetch raw observation rows from ``https://ghoapi.azureedge.net/api/<INDICATOR_CODE>``."""
    url = f"{WHO_GHO_BASE_URL}/{indicator_code}"
    data = http_utils.get_json(url, timeout=timeout, user_agent=HEALTH_PLANET_USER_AGENT)
    if not isinstance(data, dict) or not isinstance(data.get("value"), list):
        raise ValueError(f"WHO GHO payload for {indicator_code} missing 'value' list")
    return data["value"]


def _filter_who_dimension(rows: list[dict[str, Any]], key: str, preferred_order: tuple[str | None, ...]) -> list[dict[str, Any]]:
    values = {row.get(key) for row in rows}
    if len(values) <= 1:
        return rows
    for pref in preferred_order:
        if pref in values:
            return [row for row in rows if row.get(key) == pref]
    return rows


def extract_who_top5(
    indicator_cfg: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    min_countries_for_latest_year: int = 20,
    exclude_microstates: bool = True,
) -> dict[str, Any]:
    """Filter WHO GHO rows by slice (top5_high / top5_low / asia_top5 / 10yr_change_top5) and compute Top 5."""
    slice_name = str(
        indicator_cfg.get("slice")
        or ("top5_low" if indicator_cfg.get("sort_order") == "asc" else "top5_high")
    ).strip()
    if slice_name not in WHO_VALID_SLICES:
        raise ValueError(f"Unsupported WHO slice {slice_name!r}")

    country_rows = [
        row
        for row in rows
        if isinstance(row, dict)
        and str(row.get("SpatialDimType") or "").upper() == "COUNTRY"
        and _clean_text(row.get("SpatialDim"))
        and _parse_finite_float(row.get("NumericValue")) is not None
        and row.get("TimeDim") is not None
    ]
    if not country_rows:
        raise ValueError(f"WHO indicator {indicator_cfg['code']} returned zero valid country rows")

    filtered = _filter_who_dimension(
        country_rows,
        "Dim1",
        ("SEX_BTSX", "RESIDENCEAREATYPE_TOTL", None, "AGEGROUP_YEARS18-PLUS", "AGEGROUP_ALLAGES"),
    )
    filtered = _filter_who_dimension(
        filtered,
        "Dim2",
        ("RESIDENCEAREATYPE_TOTL", "AGEGROUP_YEARS18-PLUS", "AGEGROUP_ALLAGES", None),
    )

    by_year_all: dict[int, dict[str, float]] = {}
    by_year_pop: dict[int, dict[str, float]] = {}
    for row in filtered:
        try:
            year = int(str(row["TimeDim"]).strip()[:4])
        except (TypeError, ValueError):
            continue
        iso3 = _clean_text(row.get("SpatialDim")).upper()
        val = _parse_finite_float(row.get("NumericValue"))
        if not iso3 or val is None:
            continue
        if slice_name == "asia_top5" and iso3 not in ASIA_ISO3:
            continue
        by_year_all.setdefault(year, {})[iso3] = val
        if not exclude_microstates or iso3 not in WHO_MICROSTATE_ISO3:
            by_year_pop.setdefault(year, {})[iso3] = val

    min_required = 10 if slice_name == "asia_top5" else min_countries_for_latest_year
    by_year = by_year_pop
    eligible_years = [y for y, cmap in by_year.items() if len(cmap) >= min_required]
    if not eligible_years:
        eligible_years = [y for y, cmap in by_year.items() if len(cmap) >= 5]
    if not eligible_years and exclude_microstates:
        # Graceful fallback if filtering leaves fewer than 5 countries across all years
        by_year = by_year_all
        eligible_years = [y for y, cmap in by_year.items() if len(cmap) >= min_required]
        if not eligible_years:
            eligible_years = [y for y, cmap in by_year.items() if len(cmap) >= 5]
    if not eligible_years:
        raise ValueError(
            f"WHO indicator {indicator_cfg['code']} ({slice_name}) has fewer than 5 countries in any year"
        )

    latest_year = max(eligible_years)
    microstates_filtered = max(0, len(by_year_all.get(latest_year, {})) - len(by_year.get(latest_year, {})))
    unit = str(indicator_cfg["unit"])
    decimals = int(indicator_cfg.get("decimals", 1))
    base_year: int | None = None
    delta_details: dict[str, tuple[float, float]] = {}

    if slice_name == "10yr_change_top5":
        latest_map = by_year[latest_year]
        target_base = latest_year - 10
        cand_years = [
            y for y in by_year
            if (latest_year - 15) <= y <= (latest_year - 5)
        ]
        # Prefer years closest to 10 years prior with >= 20 overlapping countries (fallback >= 5)
        best_base: int | None = None
        for min_overlap in (min_countries_for_latest_year, 5):
            viable = [
                y for y in cand_years
                if len(set(latest_map.keys()) & set(by_year[y].keys())) >= min_overlap
            ]
            if viable:
                best_base = min(viable, key=lambda y: (abs(y - target_base), -y))
                break
        if best_base is None:
            raise ValueError(
                f"WHO indicator {indicator_cfg['code']} lacks baseline year (~{target_base}) for 10yr_change_top5"
            )
        base_year = best_base
        base_map = by_year[base_year]
        country_map: dict[str, float] = {}
        for iso3 in set(latest_map.keys()) & set(base_map.keys()):
            country_map[iso3] = round(latest_map[iso3] - base_map[iso3], 4)
            delta_details[iso3] = (base_map[iso3], latest_map[iso3])
        reverse = indicator_cfg.get("sort_order", "desc") != "asc"
        signed_output = True
    else:
        country_map = by_year[latest_year]
        if slice_name == "top5_high":
            reverse = True
        elif slice_name == "top5_low":
            reverse = False
        else:
            reverse = indicator_cfg.get("sort_order", "desc") != "asc"
        signed_output = False

    ranked_pairs = sorted(
        country_map.items(),
        key=lambda kv: (-kv[1] if reverse else kv[1], kv[0]),
    )
    top5_pairs = ranked_pairs[:5]
    all_values = list(country_map.values())
    global_median = round(statistics.median(all_values), 2)
    global_mean = round(statistics.mean(all_values), 2)

    if signed_output:
        abs_vals = [abs(v) for _, v in top5_pairs]
        max_abs = max(abs_vals) if abs_vals else 1.0
        min_abs = min(abs_vals) if abs_vals else 0.0
        tight_cluster = max_abs > 0 and min_abs > 0 and (min_abs / max_abs) > 0.90 and (max_abs - min_abs) > 0
    else:
        top_vals = [v for _, v in top5_pairs]
        max_val = max(top_vals) if top_vals else 1.0
        min_val = min(top_vals) if top_vals else 0.0
        tight_cluster = max_val > 0 and min_val > 0 and (min_val / max_val) > 0.90 and (max_val - min_val) > 0

    ranking_items: list[dict[str, Any]] = []
    for idx, (iso3, val) in enumerate(top5_pairs, start=1):
        name_zh = ISO3_COUNTRY_ZH.get(iso3, iso3)
        if signed_output:
            mag = abs(val)
            if tight_cluster:
                rel = (mag - min_abs) / (max_abs - min_abs)
                bar_pct = round(74.0 + rel * 26.0, 1)
            elif max_abs > 0:
                bar_pct = round(max(18.0, min(100.0, (mag / max_abs) * 100.0)), 1)
            else:
                bar_pct = 50.0
            old_v, new_v = delta_details[iso3]
            base_unit = "%" if unit == "pp" else unit
            sub_label = f"{base_year}→{latest_year}：{format_numeric(old_v, base_unit, decimals)} → {format_numeric(new_v, base_unit, decimals)}"
            note_zh = f"ISO: {iso3} · {sub_label}"
        else:
            if tight_cluster:
                rel = (val - min_val) / (max_val - min_val)
                bar_pct = round(74.0 + (rel if reverse else (1.0 - rel)) * 26.0, 1)
            elif max_val > 0:
                bar_pct = round(max(18.0, min(100.0, (val / max_val) * 100.0)), 1)
            else:
                bar_pct = 50.0
            sub_label = iso3
            note_zh = f"ISO: {iso3} · {latest_year} 年 WHO 统计"

        ranking_items.append(
            {
                "rank": idx,
                "code": iso3,
                "label_zh": name_zh,
                "sub_label": sub_label,
                "value": round(val, max(decimals, 1)),
                "value_label": format_numeric(val, unit, decimals, signed=signed_output),
                "bar_pct": bar_pct,
                "note_zh": note_zh,
            }
        )

    return {
        "indicator_code": indicator_cfg["code"],
        "slice": slice_name,
        "topic_key": who_topic_key(indicator_cfg),
        "latest_year": latest_year,
        "base_year": base_year,
        "country_count": len(country_map),
        "population_min_threshold": WHO_MIN_POPULATION if exclude_microstates else 0,
        "microstates_filtered": microstates_filtered,
        "global_median": global_median,
        "global_median_label": format_numeric(global_median, unit, decimals, signed=signed_output),
        "global_mean": global_mean,
        "global_mean_label": format_numeric(global_mean, unit, decimals, signed=signed_output),
        "ranking_items": ranking_items,
    }


def build_monday_who_payload(
    *,
    market_date: str,
    previous: dict | None = None,
    seen_ids: set[str],
    source_mode: str = "live",
    who_fetcher: Callable[[str], list[dict[str, Any]]] | None = None,
    indicators: tuple[dict[str, Any], ...] = WHO_INDICATORS,
) -> dict[str, Any]:
    """Select 1 unseen WHO GHO ``<INDICATOR_CODE>:<slice>`` topic and construct Monday payload."""
    fetcher = who_fetcher or fetch_who_indicator_rows
    unseen = [cfg for cfg in indicators if not _is_who_topic_seen(cfg, seen_ids)]
    if not unseen:
        raise RuntimeError(
            f"WHO GHO 选题库已耗尽：全部 {len(indicators)} 个唯一出题键均已发布于 history/{CHANNEL_SLUG}.json，"
            "请在 channels/health-planet/fetch_data.py 的 WHO_INDICATORS 中补充更多 WHO 官方指标或切片配置。"
        )

    errors: list[str] = []
    chosen_cfg: dict[str, Any] | None = None
    extracted: dict[str, Any] | None = None
    row_cache: dict[str, list[dict[str, Any]]] = {}

    for cfg in unseen:
        code = cfg["code"]
        tkey = who_topic_key(cfg)
        try:
            if code not in row_cache:
                row_cache[code] = fetcher(code)
            extracted = extract_who_top5(cfg, row_cache[code])
            if not eligible(previous or {}, who_history_id(cfg), market_date, evidence(extracted)):
                continue
            chosen_cfg = cfg
            break
        except Exception as exc:
            errors.append(safe_api_error("who_gho", exc))

    if chosen_cfg is None or extracted is None:
        raise RuntimeError(f"Failed to fetch any unseen WHO GHO indicator: {'; '.join(errors[:5])}")

    code = chosen_cfg["code"]
    slice_name = extracted["slice"]
    topic_key = extracted["topic_key"]
    latest_year = extracted["latest_year"]
    base_year = extracted["base_year"]
    meta = SLOT_METADATA["mon"]
    lead = extracted["ranking_items"][0]

    if slice_name == "asia_top5":
        scope_zh = "亚洲"
        hero_stat_label = f"亚洲第 1 · {lead['label_zh']}"
        hero_stat_sub = f"统计年份 {latest_year} 年 · 覆盖亚洲 {extracted['country_count']} 个国家/地区"
        benchmark_label = "亚洲中位数参考"
        benchmark_sub = f"基于 {latest_year} 年 {extracted['country_count']} 个亚洲国家/地区 WHO 数据"
        year_ref = str(latest_year)
    elif slice_name == "10yr_change_top5" and base_year is not None:
        scope_zh = "全球"
        hero_stat_label = f"10年变化第 1 · {lead['label_zh']}"
        hero_stat_sub = f"对比周期 {base_year}–{latest_year} 年 · 覆盖全球 {extracted['country_count']} 个国家/地区"
        benchmark_label = "全球 10 年变化中位数"
        benchmark_sub = f"基于 {base_year}→{latest_year} 年 {extracted['country_count']} 国 WHO 同期变化"
        year_ref = f"{base_year}-{latest_year}"
    else:
        scope_zh = "全球"
        hero_stat_label = f"全球第 1 · {lead['label_zh']}"
        hero_stat_sub = f"统计年份 {latest_year} 年 · 覆盖全球 {extracted['country_count']} 个国家/地区"
        benchmark_label = "全球中位数参考"
        benchmark_sub = f"基于 {latest_year} 年 {extracted['country_count']} 个国家/地区 WHO 数据"
        year_ref = str(latest_year)

    payload: dict[str, Any] = {
        "schema_version": 1,
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "market_date": market_date,
        "source_mode": source_mode,
        "slot": "mon",
        "kind": meta["kind"],
        "column_badge": meta["column_badge"],
        "column_name_zh": meta["column_name_zh"],
        "category_zh": chosen_cfg["category_zh"],
        "history_id": who_history_id(chosen_cfg),
        "title_zh": chosen_cfg["title_zh"],
        "subtitle_zh": chosen_cfg["subtitle_zh"],
        "metric_label_zh": chosen_cfg["metric_label_zh"],
        "unit": chosen_cfg["unit"],
        "is_caution_metric": bool(chosen_cfg.get("is_caution_metric", False)),
        "hero_stat_label": hero_stat_label,
        "hero_stat_value": lead["value_label"],
        "hero_stat_sub": hero_stat_sub,
        "ranking_items": extracted["ranking_items"],
        "benchmark_label_zh": benchmark_label,
        "benchmark_value_label": extracted["global_median_label"],
        "benchmark_sub_zh": benchmark_sub,
        "takeaway_zh": chosen_cfg["takeaway_zh"],
        "cta_question_zh": f"这份{scope_zh}{chosen_cfg['category_zh']}榜单，哪个国家的数据最让你意外？",
        "source_name": "WHO GHO",
        "source_ref": f"WHO GHO · {code} ({year_ref})",
        "source_url": f"{WHO_GHO_BASE_URL}/{code}",
        "disclaimer": MEDICAL_DISCLAIMER,
        "who_meta": {
            "indicator_code": code,
            "slice": slice_name,
            "topic_key": topic_key,
            "latest_year": latest_year,
            "base_year": base_year,
            "country_count": extracted["country_count"],
            "global_median": extracted["global_median"],
            "global_mean": extracted["global_mean"],
            "sort_order": chosen_cfg.get("sort_order", "desc"),
            "catalog_size": len(indicators),
            "dedup_skipped_count": len(indicators) - len(unseen),
        },
        "errors": errors,
    }
    payload["quality_gate"] = validate_medical_compliance(payload)
    return payload


# ---------------------------------------------------------------------------
# Slot 2: Wednesday — USDA FoodData Central (165-food catalog × 58 topics)
# ---------------------------------------------------------------------------

def load_usda_foods_catalog(
    path: Path = USDA_FOODS_CATALOG_PATH,
) -> dict[int, dict[str, Any]]:
    """Load verified non-branded USDA foods catalog keyed by official ``fdc_id``."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    foods = raw.get("foods") if isinstance(raw, dict) else None
    if not isinstance(foods, list) or not foods:
        raise ValueError(f"USDA foods catalog {path} is empty or invalid")

    by_id: dict[int, dict[str, Any]] = {}
    for entry in foods:
        if not isinstance(entry, dict):
            continue
        fdc_id = int(entry["fdc_id"])
        data_type = str(entry.get("data_type") or "").strip()
        if data_type not in USDA_ALLOWED_DATA_TYPES:
            raise ValueError(
                f"USDA catalog food fdc_id={fdc_id} has disallowed data_type={data_type!r} "
                f"(allowed={sorted(USDA_ALLOWED_DATA_TYPES)})"
            )
        if fdc_id in by_id:
            raise ValueError(f"Duplicate fdc_id={fdc_id} in {path}")
        by_id[fdc_id] = entry
    return by_id


def load_usda_topics(path: Path = USDA_TOPICS_PATH) -> list[dict[str, Any]]:
    """Load multi-dimensional Wednesday USDA topics matrix from ``data/usda_topics.json``."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    topics = raw.get("topics") if isinstance(raw, dict) else None
    if not isinstance(topics, list) or not topics:
        raise ValueError(f"USDA topics file {path} is empty or invalid")
    return topics


def _extract_last_wednesday_traits(
    history_data: dict[str, Any] | None,
    topics_by_id: dict[str, dict[str, Any]],
) -> dict[str, str]:
    """Find nutrient_number, food_group, and subtype of the most recent Wednesday publication."""
    if not isinstance(history_data, dict):
        return {}
    entries = history_data.get("entries")
    if not isinstance(entries, dict):
        return {}

    wed_records: list[tuple[str, str, str, dict[str, Any]]] = []
    for item_id, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        is_wed = (
            str(meta.get("slot") or "").strip().lower() == "wed"
            or str(item_id).strip().startswith("usda:")
        )
        if not is_wed:
            continue
        sort_date = str(meta.get("market_date") or "")
        sort_rec = str(entry.get("recorded_at") or "")
        wed_records.append((sort_date, sort_rec, str(item_id).strip(), meta))

    if not wed_records:
        return {}

    wed_records.sort(key=lambda r: (r[0], r[1], r[2]))
    _, _, last_id, last_meta = wed_records[-1]
    topic_ref = topics_by_id.get(last_id) or {}
    return {
        "topic_id": last_id,
        "nutrient_number": str(last_meta.get("nutrient_number") or topic_ref.get("nutrient_number") or "").strip(),
        "food_group": str(last_meta.get("food_group") or topic_ref.get("food_group") or "").strip(),
        "subtype": str(last_meta.get("subtype") or topic_ref.get("subtype") or "").strip(),
    }


def select_next_usda_topic(
    topics: list[dict[str, Any]],
    seen_ids: set[str],
    *,
    history_data: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Select the next unseen USDA topic, prioritizing avoiding last week's nutrient & food group."""
    topics_by_id = {str(t.get("topic_id") or "").strip(): t for t in topics}
    unseen = [t for t in topics if str(t.get("topic_id") or "").strip() not in seen_ids]
    if not unseen:
        raise RuntimeError(
            f"USDA FDC 选题库已耗尽：全部 {len(topics)} 组选题均已发布于 history/{CHANNEL_SLUG}.json，"
            "请在 channels/health-planet/data/usda_topics.json 中补充更多营养榜单选题。"
        )

    last_traits = _extract_last_wednesday_traits(history_data, topics_by_id)
    last_nutrient = last_traits.get("nutrient_number", "")
    last_group = last_traits.get("food_group", "")
    last_subtype = last_traits.get("subtype", "")

    if not last_nutrient and not last_group:
        return unseen[0], {"last_wed": last_traits, "rotation_tier": "initial"}

    tier0 = [
        t for t in unseen
        if str(t.get("nutrient_number") or "") != last_nutrient
        and str(t.get("food_group") or "") != last_group
        and str(t.get("subtype") or "") != last_subtype
    ]
    if tier0:
        return tier0[0], {"last_wed": last_traits, "rotation_tier": "avoid_nutrient_group_subtype"}

    tier1 = [
        t for t in unseen
        if str(t.get("nutrient_number") or "") != last_nutrient
        and str(t.get("food_group") or "") != last_group
    ]
    if tier1:
        return tier1[0], {"last_wed": last_traits, "rotation_tier": "avoid_nutrient_and_group"}

    tier2 = [
        t for t in unseen
        if str(t.get("nutrient_number") or "") != last_nutrient
        or str(t.get("food_group") or "") != last_group
    ]
    if tier2:
        return tier2[0], {"last_wed": last_traits, "rotation_tier": "avoid_nutrient_or_group"}

    return unseen[0], {"last_wed": last_traits, "rotation_tier": "fallback_any_unseen"}


def fetch_usda_foods_by_ids(
    fdc_ids: list[int],
    api_key: str,
    *,
    timeout: float = 20.0,
    max_attempts: int | None = None,
) -> dict[int, dict[str, Any]]:
    """Batch-fetch official food records from ``POST https://api.nal.usda.gov/fdc/v1/foods``."""
    url = f"{USDA_FDC_BASE_URL}/foods"
    attempts = max_attempts if max_attempts is not None else (1 if api_key == "DEMO_KEY" else 2)
    resp = http_utils.post_json(
        url,
        params={"api_key": api_key},
        json_body={"fdcIds": [int(x) for x in fdc_ids], "format": "abridged"},
        timeout=timeout,
        max_attempts=attempts,
        user_agent=HEALTH_PLANET_USER_AGENT,
    )
    if not isinstance(resp, list):
        raise ValueError("USDA FDC /foods response must be a JSON array")
    by_id: dict[int, dict[str, Any]] = {}
    for entry in resp:
        if not isinstance(entry, dict) or entry.get("fdcId") is None:
            continue
        data_type = str(entry.get("dataType") or "").strip()
        if data_type and data_type not in USDA_ALLOWED_DATA_TYPES:
            # Strictly exclude commercial Branded noise
            continue
        by_id[int(entry["fdcId"])] = entry
    return by_id


def _extract_usda_nutrient_amount(
    food_record: dict[str, Any],
    *,
    nutrient_number: str,
    nutrient_id: int | None = None,
) -> float | None:
    nutrients = food_record.get("foodNutrients")
    if not isinstance(nutrients, list):
        return None
    target_num = str(nutrient_number).strip()
    alt_nums: tuple[str, ...] = (target_num,)
    if target_num == "208":
        alt_nums = ("208", "957", "958")
    elif target_num == "269":
        alt_nums = ("269", "269.3")
    elif target_num == "417":
        alt_nums = ("417", "435")

    for target in alt_nums:
        for n in nutrients:
            if not isinstance(n, dict):
                continue
            num = str(n.get("number") or n.get("nutrientNumber") or (n.get("nutrient") or {}).get("number") or "").strip()
            nid = n.get("nutrientId") or (n.get("nutrient") or {}).get("id")
            if num == target or (target == target_num and nutrient_id is not None and nid is not None and int(nid) == int(nutrient_id)):
                raw_val = n.get("amount") if n.get("amount") is not None else n.get("value")
                val = _parse_finite_float(raw_val)
                if val is not None:
                    return val
    return None


def _build_usda_food_note(
    food: dict[str, Any],
    *,
    metric_mode: str,
    raw_per_100g: float,
    energy_kcal: float,
    unit: str,
    decimals: int,
) -> str:
    form_zh = str(food.get("form_zh") or "每100g").strip()
    kcal_int = round(energy_kcal)
    if metric_mode == "per_100kcal":
        per100_str = format_numeric(raw_per_100g, unit, decimals)
        return f"每100g {per100_str} · {kcal_int} kcal · {form_zh}"
    return f"{kcal_int} kcal · {form_zh} · FDC#{food['fdc_id']}"


def extract_recent_usda_fdc_ids(
    history_data: dict[str, Any] | None,
    *,
    max_runs: int = USDA_FOOD_COOLDOWN_RUNS,
) -> set[int]:
    """Return FDC IDs featured in the most recent ``max_runs`` Wednesday USDA boards."""
    if not isinstance(history_data, dict) or max_runs <= 0:
        return set()
    entries = history_data.get("entries")
    if not isinstance(entries, dict):
        return set()

    wed_records: list[tuple[str, str, list[int]]] = []
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        slot = str(meta.get("slot") or "").strip().lower()
        if slot != "wed" and not str(key).startswith("usda:"):
            continue
        raw_ids = meta.get("top5_fdc_ids") or meta.get("fdc_ids")
        if not isinstance(raw_ids, list):
            continue
        parsed_ids: list[int] = []
        for raw_fid in raw_ids:
            try:
                parsed_ids.append(int(raw_fid))
            except (TypeError, ValueError):
                continue
        if not parsed_ids:
            continue
        mdate = str(meta.get("market_date") or entry.get("date_toronto") or "")
        rec_at = str(entry.get("recorded_at") or "")
        wed_records.append((mdate, rec_at, parsed_ids))

    wed_records.sort(key=lambda item: (item[0], item[1]), reverse=True)
    cooled: set[int] = set()
    for _mdate, _rec_at, fids in wed_records[:max_runs]:
        cooled.update(fids)
    return cooled


def build_wednesday_usda_payload(
    *,
    market_date: str,
    seen_ids: set[str],
    source_mode: str = "live",
    history_data: dict[str, Any] | None = None,
    usda_api_key: str | None = None,
    allow_demo_key: bool = True,
    catalog_path: Path = USDA_FOODS_CATALOG_PATH,
    topics_path: Path = USDA_TOPICS_PATH,
    usda_fetcher: Callable[[list[int], str], dict[int, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Select 1 unseen USDA nutrition topic, batch-verify candidates via POST /fdc/v1/foods, and build Top 5."""
    catalog = load_usda_foods_catalog(catalog_path)
    topics = load_usda_topics(topics_path)

    topic, rotation_info = select_next_usda_topic(
        topics,
        seen_ids,
        history_data=history_data,
    )
    topic_id = str(topic["topic_id"]).strip()
    nutrient_number = str(topic["nutrient_number"]).strip()
    nutrient_id = int(topic.get("nutrient_id") or 0) or None
    metric_mode = str(topic.get("metric_mode") or "per_100g").strip()
    sort_order = str(topic.get("sort_order") or "desc").strip().lower()
    unit = str(topic["unit"]).strip()
    per_label = str(topic.get("per_label") or ("每 100 kcal" if metric_mode == "per_100kcal" else "每 100g")).strip()

    candidate_ids = [int(x) for x in topic["candidate_fdc_ids"]]
    missing_ids = [fid for fid in candidate_ids if fid not in catalog]
    if missing_ids:
        raise ValueError(f"USDA topic {topic_id} references unknown fdc_id(s): {missing_ids}")

    # Resolve API key: explicit param -> env USDA_FDC_API_KEY -> DEMO_KEY (in live mode) -> offline fallback
    offline_env = os.environ.get("USDA_FDC_OFFLINE", "").strip().lower() in {"1", "true", "yes"}
    api_key_source = "offline"
    effective_key = ""
    if source_mode != "demo" and not offline_env:
        if usda_api_key is not None:
            effective_key = usda_api_key.strip()
            api_key_source = "explicit_key" if effective_key else "offline"
        else:
            env_key = os.environ.get("USDA_FDC_API_KEY", "").strip()
            if env_key:
                effective_key = env_key
                api_key_source = "env_key"
            elif allow_demo_key:
                effective_key = "DEMO_KEY"
                api_key_source = "demo_key"

    errors: list[str] = []
    usda_mode = "curated_verified_offline"
    live_records: dict[int, dict[str, Any]] = {}

    if effective_key:
        fetcher = usda_fetcher or fetch_usda_foods_by_ids
        try:
            live_records = fetcher(candidate_ids, effective_key)
            if live_records:
                usda_mode = (
                    "live_api_verified_demo_key"
                    if api_key_source == "demo_key"
                    else "live_api_verified"
                )
        except Exception as exc:
            errors.append(safe_api_error("usda_fdc_live_verify", exc))
            usda_mode = "curated_fallback_after_api_error"

    enriched_items: list[dict[str, Any]] = []
    used_data_types: set[str] = set()

    for fdc_id in candidate_ids:
        food = catalog[fdc_id]
        nutrients_map = food.get("nutrients_per_100g") or {}
        raw_val = _parse_finite_float(nutrients_map.get(nutrient_number))
        energy_kcal = _parse_finite_float(food.get("energy_kcal")) or _parse_finite_float(nutrients_map.get("208")) or 0.0
        data_type = str(food.get("data_type") or "SR Legacy").strip()
        verified_live = False

        if fdc_id in live_records:
            rec = live_records[fdc_id]
            live_dt = str(rec.get("dataType") or "").strip()
            if live_dt in USDA_ALLOWED_DATA_TYPES:
                data_type = live_dt
            live_val = _extract_usda_nutrient_amount(
                rec,
                nutrient_number=nutrient_number,
                nutrient_id=nutrient_id,
            )
            if live_val is not None:
                raw_val = live_val
                verified_live = True
            if metric_mode == "per_100kcal":
                live_kcal = _extract_usda_nutrient_amount(rec, nutrient_number="208", nutrient_id=1008)
                if live_kcal is not None and live_kcal > 0:
                    energy_kcal = live_kcal

        if raw_val is None:
            continue
        if metric_mode == "per_100kcal":
            if energy_kcal <= 0:
                continue
            computed_val = (raw_val / energy_kcal) * 100.0
        else:
            computed_val = raw_val

        enriched_items.append(
            {
                "fdc_id": fdc_id,
                "data_type": data_type,
                "label_zh": str(food["name_zh"]).strip(),
                "name_en": str(food.get("name_en") or "").strip(),
                "food": food,
                "raw_per_100g": round(raw_val, 2),
                "energy_kcal": round(energy_kcal, 1),
                "value": round(computed_val, 2),
                "verified_live": verified_live,
            }
        )

    if len(enriched_items) < 5:
        raise ValueError(f"USDA topic {topic_id} yielded fewer than 5 computable foods ({len(enriched_items)})")

    reverse = sort_order != "asc"
    enriched_items.sort(key=lambda x: (-x["value"] if reverse else x["value"], x["fdc_id"]))
    cooled_fdc_ids = extract_recent_usda_fdc_ids(history_data)
    if cooled_fdc_ids:
        fresh_items = [x for x in enriched_items if x["fdc_id"] not in cooled_fdc_ids]
        cooled_items = [x for x in enriched_items if x["fdc_id"] in cooled_fdc_ids]
        if len(fresh_items) >= 5:
            top5 = fresh_items[:5]
        else:
            # Prefer all non-cooled foods first, backfill remaining slots cleanly, and keep rank order monotonic
            top5 = (fresh_items + cooled_items)[:5]
            top5.sort(key=lambda x: (-x["value"] if reverse else x["value"], x["fdc_id"]))
    else:
        top5 = enriched_items[:5]

    top5_fdc_set = {x["fdc_id"] for x in top5}
    cooldown_excluded_fdc_ids = sorted(
        x["fdc_id"] for x in enriched_items if x["fdc_id"] in cooled_fdc_ids and x["fdc_id"] not in top5_fdc_set
    )

    for item in top5:
        used_data_types.add(item["data_type"])
    dataset_label = " / ".join(sorted(used_data_types)) if used_data_types else "SR Legacy"

    top_vals = [x["value"] for x in top5]
    max_val = max(top_vals) if top_vals else 1.0
    min_val = min(top_vals) if top_vals else 0.0
    decimals = 0 if unit in {"mg", "μg", "kcal"} and max_val >= 100 else 1

    ranking_items: list[dict[str, Any]] = []
    for idx, item in enumerate(top5, start=1):
        if not reverse and max_val > 0:
            # For ascending low-sugar boards, keep bars legible and proportional to actual values
            bar_pct = round(max(16.0, min(100.0, (item["value"] / max_val) * 100.0)), 1)
        elif max_val > 0:
            bar_pct = round(max(16.0, min(100.0, (item["value"] / max_val) * 100.0)), 1)
        else:
            bar_pct = 50.0
        note_zh = _build_usda_food_note(
            item["food"],
            metric_mode=metric_mode,
            raw_per_100g=item["raw_per_100g"],
            energy_kcal=item["energy_kcal"],
            unit=unit,
            decimals=decimals,
        )
        ranking_items.append(
            {
                "rank": idx,
                "code": f"FDC#{item['fdc_id']}",
                "fdc_id": item["fdc_id"],
                "data_type": item["data_type"],
                "label_zh": item["label_zh"],
                "sub_label": note_zh,
                "value": item["value"],
                "value_label": format_numeric(item["value"], unit, decimals),
                "bar_pct": bar_pct,
                "note_zh": note_zh,
                "verified_live": item["verified_live"],
            }
        )

    meta = SLOT_METADATA["wed"]
    lead = ranking_items[0]
    runner_up = ranking_items[1]
    all_fdc_ref = ",".join(str(x["fdc_id"]) for x in ranking_items)
    unseen_count = sum(1 for t in topics if str(t.get("topic_id") or "").strip() not in seen_ids)

    payload: dict[str, Any] = {
        "schema_version": 1,
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "market_date": market_date,
        "source_mode": source_mode,
        "slot": "wed",
        "kind": meta["kind"],
        "column_badge": meta["column_badge"],
        "column_name_zh": meta["column_name_zh"],
        "category_zh": str(topic["category_zh"]),
        "history_id": topic_id,
        "title_zh": str(topic["title_zh"]),
        "subtitle_zh": str(topic["subtitle_zh"]),
        "metric_label_zh": f"{per_label}{topic['nutrient_name_zh']}",
        "unit": unit,
        "is_caution_metric": bool(topic.get("is_caution_metric", False)),
        "hero_stat_label": f"榜首 · {lead['label_zh']}（{per_label}）",
        "hero_stat_value": lead["value_label"],
        "hero_stat_sub": f"第 2 名 {runner_up['label_zh']} {runner_up['value_label']} · USDA 官方数据库实测",
        "ranking_items": ranking_items,
        "benchmark_label_zh": "营养摄入参考",
        "benchmark_value_label": str(topic["nutrient_name_zh"]),
        "benchmark_sub_zh": str(topic["reference_note_zh"]),
        "takeaway_zh": (
            f"按{per_label}比较{topic['nutrient_name_zh']}，"
            f"本期五种食物中，{lead['label_zh']}{'最高' if reverse else '最低'}"
            f"（{lead['value_label']}），其次是{runner_up['label_zh']}（{runner_up['value_label']}）。"
        ),
        "cta_question_zh": f"这份「{topic['category_zh']}」里，你最常吃哪一种？",
        "source_name": "USDA FDC",
        "source_ref": f"USDA FDC ({dataset_label}) · IDs:{all_fdc_ref}",
        "source_url": "https://fdc.nal.usda.gov/",
        "disclaimer": MEDICAL_DISCLAIMER,
        "usda_meta": {
            "topic_id": topic_id,
            "subtype": str(topic.get("subtype") or "category_top5"),
            "subtype_zh": str(topic.get("subtype_zh") or ""),
            "food_group": str(topic.get("food_group") or "mixed"),
            "food_group_zh": str(topic.get("food_group_zh") or ""),
            "metric_mode": metric_mode,
            "nutrient_number": nutrient_number,
            "nutrient_id": nutrient_id,
            "nutrient_name_zh": topic["nutrient_name_zh"],
            "usda_mode": usda_mode,
            "api_key_source": api_key_source,
            "candidate_fdc_ids": candidate_ids,
            "fdc_ids": [x["fdc_id"] for x in ranking_items],
            "food_cooldown_runs": USDA_FOOD_COOLDOWN_RUNS,
            "cooldown_excluded_fdc_ids": cooldown_excluded_fdc_ids,
            "catalog_food_count": len(catalog),
            "catalog_size": len(topics),
            "dedup_skipped_count": len(topics) - unseen_count,
            "rotation": rotation_info,
        },
        "errors": errors,
    }
    payload["quality_gate"] = validate_medical_compliance(payload)
    return payload


# ---------------------------------------------------------------------------
# Slot 3: Friday — Europe PMC REST API (keyless + purified + Chinese localized)
# ---------------------------------------------------------------------------

def fetch_europe_pmc_articles(
    *,
    query: str = EUROPE_PMC_QUERY,
    page_size: int = 50,
    timeout: float = 25.0,
) -> list[dict[str, Any]]:
    """Fetch recent peer-reviewed health studies from Europe PMC REST search API (keyless)."""
    if "HAS_ABSTRACT:Y" not in query.upper():
        query = f"({query}) AND HAS_ABSTRACT:Y"
    data = http_utils.get_json(
        EUROPE_PMC_SEARCH_URL,
        params={
            "query": query,
            "format": "json",
            "resultType": "core",
            "pageSize": page_size,
            "sort": "P_PDATE_D desc",
        },
        timeout=timeout,
        user_agent=HEALTH_PLANET_USER_AGENT,
    )
    results = ((data or {}).get("resultList") or {}).get("result")
    if not isinstance(results, list):
        raise ValueError("Europe PMC response missing resultList.result array")
    return results


def _canonical_top_journal(article: dict[str, Any]) -> str | None:
    journal_info = article.get("journalInfo") if isinstance(article.get("journalInfo"), dict) else {}
    journal_obj = journal_info.get("journal") if isinstance(journal_info.get("journal"), dict) else {}
    candidates = [
        article.get("journalTitle"),
        journal_obj.get("medlineAbbreviation"),
        journal_obj.get("isoabbreviation"),
        journal_obj.get("title"),
    ]
    for cand in candidates:
        cleaned = _clean_text(cand).lower().rstrip(".")
        if cleaned in TOP_JOURNAL_ALIASES:
            return TOP_JOURNAL_ALIASES[cleaned]
    return None


def _extract_epmc_pub_types(article: dict[str, Any]) -> list[str]:
    types: list[str] = []
    pt_list = article.get("pubTypeList")
    if isinstance(pt_list, dict):
        raw_pts = pt_list.get("pubType")
        if isinstance(raw_pts, str):
            types.append(raw_pts)
        elif isinstance(raw_pts, list):
            types.extend(str(x) for x in raw_pts if x)
    raw_pt = article.get("pubType")
    if isinstance(raw_pt, str) and raw_pt.strip():
        types.append(raw_pt)
    elif isinstance(raw_pt, list):
        types.extend(str(x) for x in raw_pt if x)
    return [_clean_text(t).lower() for t in types if _clean_text(t)]


def is_eligible_epmc_research_article(article: dict[str, Any]) -> tuple[bool, int, str]:
    """Check whether a Europe PMC article is an original research study with abstract.

    Returns ``(eligible, priority_score, reason)``. Rejects Letters, Comments,
    Editorials, Errata, Corrections, and abstract-less items.
    """
    raw_title = _clean_text(article.get("title"))
    if not raw_title:
        return False, 0, "missing_title"
    if _EPMC_NOISE_TITLE_RE.match(raw_title):
        return False, 0, "noise_title"

    pub_types = _extract_epmc_pub_types(article)
    for pt in pub_types:
        if pt in EPMC_EXCLUDED_PUB_TYPES:
            return False, 0, f"excluded_pub_type:{pt}"
        if any(bad in pt for bad in ("erratum", "corrigendum", "retraction", "editorial", "letter", "comment")):
            return False, 0, f"excluded_pub_type:{pt}"

    abstract_text = _clean_text(article.get("abstractText"))
    if len(abstract_text) < 80:
        return False, 0, "missing_or_short_abstract"
    if _EPMC_ERRATUM_ABSTRACT_RE.match(abstract_text):
        return False, 0, "erratum_abstract"

    # Compute research quality priority score (Journal Article + clinical/cohort/meta-analysis favored)
    score = 0
    combined_lower = f"{raw_title} {abstract_text}".lower()
    if any(pt in {"journal article", "research-article"} for pt in pub_types):
        score += 20
    if any(pt in EPMC_PREFERRED_STUDY_PUB_TYPES for pt in pub_types):
        score += 30
    if any(
        kw in combined_lower
        for kw in (
            "randomized", "randomised", "meta-analysis", "systematic review",
            "prospective cohort", "cohort study", "clinical trial", "population-based",
            "mendelian randomization",
        )
    ):
        score += 20
    if re.search(r"\b(?:OBJECTIVE|METHODS|RESULTS|FINDINGS|CONCLUSIONS|INTERPRETATION)\s*:", abstract_text, re.IGNORECASE):
        score += 10
    if re.search(r"\b\d[\d,]*(?:\.\d+)?\s*(?:%|adults|participants|patients|individuals|years|weeks)\b", abstract_text, re.IGNORECASE):
        score += 5
    return True, score, "ok"


def _classify_research_theme(text: str) -> tuple[str, str, str]:
    lowered = text.lower()
    if any(k in lowered for k in ("sleep", "insomnia", "circadian", "melatonin", "nap", "bedtime")):
        return "睡眠科学", "睡眠与节律新证据", "规律作息与稳定入睡起床节律，是守护心血管与日间精力的重要基础。"
    if any(k in lowered for k in ("exercise", "physical activity", "walking", "step", "aerobic", "resistance", "sedentary", "cadence")):
        return "运动代谢", "日常运动循证新发现", "循序渐进提升日常中高强度活动与步频，可带来可量化的心肺与代谢收益。"
    if any(k in lowered for k in ("diet", "nutrition", "ultra-processed", "fiber", "fibre", "mediterranean", "protein", "sugar", "sodium", "coffee")):
        return "饮食营养", "饮食与营养顶刊速递", "以天然少加工食物、足量蔬果纤维和控盐控糖为核心，长期饮食模式比单一食物更重要。"
    if any(k in lowered for k in ("hypertension", "blood pressure", "cardiovascular", "heart", "stroke", "cholesterol")):
        return "心血管健康", "心血管循证研究速递", "早期监测血压血脂并坚持生活方式干预，是降低远期心血管风险的循证共识。"
    if any(k in lowered for k in ("diabetes", "glycemic", "glucose", "insulin", "obesity", "bmi", "weight")):
        return "代谢健康", "血糖与体重循证新知", "维持健康腰围、均衡碳水与规律运动，有助于长期稳定血糖与胰岛素敏感性。"
    if any(k in lowered for k in ("longevity", "aging", "ageing", "lifespan", "mortality", "healthy aging")):
        return "健康长寿", "长寿与健康老龄化研究", "健康老龄化重在多维度生活习惯协同，而非依赖单一概念或短期极端方案。"
    return "循证健康", "顶刊健康研究速递", "顶刊循证研究为我们提供人群趋势参考，具体健康决策仍建议结合体检咨询专业医生。"


def _detect_study_design_zh(pub_types: list[str], combined_text: str) -> tuple[str, str]:
    lowered = combined_text.lower()
    pt_set = {pt.strip().lower() for pt in pub_types}
    # Specific structured NLM/Europe PMC publication types outrank keywords
    # which can describe prior studies rather than the paper itself.
    if "meta-analysis" in pt_set:
        return "荟萃分析", "荟萃分析"
    if "systematic review" in pt_set:
        return "系统综述", "系统综述"
    if "randomized controlled trial" in pt_set:
        return "随机对照临床试验 (RCT)", "临床试验"
    if "observational study" in pt_set:
        return "观察性人群研究", "人群研究"
    if "clinical trial" in pt_set:
        return "临床试验", "临床试验"
    if "review" in pt_set:
        return "综述研究", "综述研究"
    if "cohort" in lowered:
        if re.search(r"\bprospective\s+cohort\b", lowered):
            return "前瞻性人群队列研究", "队列研究"
        if re.search(r"\bretrospective\s+cohort\b", lowered):
            return "回顾性人群队列研究", "队列研究"
        return "人群队列研究", "队列研究"
    if "population-based" in lowered or "observational" in lowered:
        return "观察性人群研究", "人群研究"
    nonrandom = re.search(r"\b(?:non[-\s]?random[izs]\w*|not\s+(?:been\s+)?random[izs]\w*|without\s+random[izs]\w*)", lowered)
    if not nonrandom and re.search(r"\brandomi[sz]ed(?:\s+controlled)?\s+(?:clinical\s+)?trial\b", lowered):
        return "随机对照临床试验 (RCT)", "临床试验"
    if "meta-analysis" in lowered or "systematic review" in lowered:
        return "系统综述与荟萃分析", "综述研究"
    return "同行评审临床研究", "原创研究"


def _extract_quantitative_cues(abstract_text: str) -> dict[str, str]:
    """Extract concise bilingual sample size, duration, and effect metrics from an English abstract."""
    cues: dict[str, str] = {}
    sample_m = re.search(
        r"\b(?:n\s*=\s*)?(\d{1,3}(?:,\d{3})+|\d{3,6})\s+(adults|participants|patients|individuals|men|women|people|subjects|children)\b",
        abstract_text,
        re.IGNORECASE,
    )
    if sample_m:
        cues["sample_zh"] = f"约 {sample_m.group(1)} 名受试者"

    # A bare age or exposure duration must never be described as follow-up.
    # Require explicit follow-up/observation context immediately around the number.
    duration = r"(\d+(?:\.\d+)?(?:\s*[-–]\s*\d+(?:\.\d+)?)?)\s*[- ]?\s*(years?|months?|weeks?)"
    patterns = (
        r"\b(?:followed\s+(?:up\s+)?for|follow[- ]?up\s+(?:period\s+)?(?:of|was|for)|observed\s+for)\s+(?:(?:a\s+)?(?:median|mean|average)\s+(?:of\s+)?)?" + duration + r"\b",
        r"\b" + duration + r"\s+(?:of\s+)?follow[- ]?up\b",
    )
    durations = [m for pattern in patterns if (m := re.search(pattern, abstract_text, re.IGNORECASE))]
    if durations:
        dur_m = min(durations, key=lambda m: m.start())
        unit_map = {"year": "年", "month": "个月", "week": "周"}
        raw_u = dur_m.group(2).lower().rstrip("s")
        cues["duration_zh"] = f"随访/周期约 {dur_m.group(1)} {unit_map.get(raw_u, raw_u)}"

    effect_m = re.search(
        r"(\d+(?:\.\d+)?%\s+(?:lower|higher|reduced|decreased|increased)\s+[a-z][a-z\s-]{3,36}|"
        r"(?:HR|OR|RR)\s*[=:,]?\s*0?\.\d+(?:\s*\(95%\s*CI[^)]{1,24}\))?)",
        abstract_text,
        re.IGNORECASE,
    )
    if effect_m:
        cues["metric_en"] = _truncate(effect_m.group(1).strip(" .,;"), 48)
    return cues


def _extract_abstract_sections(abstract_text: str) -> dict[str, str]:
    cleaned = _clean_text(abstract_text)
    if not cleaned:
        raise ValueError("Article abstractText is empty")
    section_re = re.compile(
        r"\b(BACKGROUND|IMPORTANCE|OBJECTIVE|METHODS|DESIGN|PARTICIPANTS|RESULTS|FINDINGS|INTERPRETATION|CONCLUSIONS?)\s*:\s*",
        re.IGNORECASE,
    )
    parts = section_re.split(cleaned)
    sections: dict[str, str] = {}
    if len(parts) >= 3:
        for i in range(1, len(parts) - 1, 2):
            sec_name = parts[i].upper()
            sec_body = parts[i + 1].strip()
            if sec_body:
                sections[sec_name] = sec_body
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if len(s.strip()) >= 25]
    return {
        "context": (
            sections.get("OBJECTIVE")
            or sections.get("IMPORTANCE")
            or sections.get("BACKGROUND")
            or sections.get("METHODS")
            or (sentences[0] if sentences else cleaned)
        ),
        "findings": (
            sections.get("FINDINGS")
            or sections.get("RESULTS")
            or (sentences[1] if len(sentences) >= 2 else cleaned)
        ),
        "conclusion": (
            sections.get("CONCLUSIONS")
            or sections.get("CONCLUSION")
            or sections.get("INTERPRETATION")
            or (sentences[-1] if sentences else cleaned)
        ),
    }


def _build_epmc_structured_zh_fallback(
    *,
    journal: str,
    pub_year: str,
    paper_title: str,
    abstract_text: str,
    pub_types: list[str],
    theme_zh: str,
    domain_guidance_zh: str,
) -> dict[str, Any]:
    """Zero-LLM-key structured Chinese framing + concise bilingual data highlights (no English wall)."""
    study_design_zh, study_short_zh = _detect_study_design_zh(pub_types, f"{paper_title} {abstract_text}")
    cues = _extract_quantitative_cues(abstract_text)
    sections = _extract_abstract_sections(abstract_text)

    scope_bits = [bit for bit in (cues.get("sample_zh"), cues.get("duration_zh")) if bit]
    scope_zh = "，".join(scope_bits) if scope_bits else "同行评审原始临床/人群证据"
    short_title_en = _truncate(paper_title, 66)
    finding_snippet = cues.get("metric_en") or _truncate(sections["findings"], 58)
    conclusion_snippet = _truncate(sections["conclusion"], 54)

    title_zh = f"{journal} 最新{theme_zh}{study_short_zh}"
    paper_title_zh = f"【{theme_zh} · {study_short_zh}】{short_title_en}"
    if cues.get("metric_en"):
        summary_zh = (
            f"【{journal} {pub_year} · {study_design_zh}】聚焦{theme_zh}（{scope_zh}），"
            f"关键量化指标：{cues['metric_en']}。"
        )
    else:
        summary_zh = (
            f"【{journal} {pub_year} · {study_design_zh}】聚焦{theme_zh}（{scope_zh}），"
            f"核心要点：{_truncate(sections['conclusion'], 52)}"
        )

    key_points = [
        {
            "tag": "研究概况",
            "text": f"发表于顶刊 {journal}（{pub_year}），属{study_design_zh}；覆盖{scope_zh}。",
        },
        {
            "tag": "核心数据",
            "text": f"关键实证数据（双语核对）：{finding_snippet}",
        },
        {
            "tag": "循证启示",
            "text": f"{domain_guidance_zh}（原文结论：{conclusion_snippet}）",
        },
    ]
    return {
        "title_zh": _truncate(title_zh, 30),
        "paper_title_zh": _truncate(paper_title_zh, 96),
        "summary_zh": _truncate(summary_zh, 130),
        "key_points": key_points,
        "takeaway_zh": _truncate(f"{summary_zh} {domain_guidance_zh}", 140),
        "localization_mode": "structured_zh_bilingual",
    }


def localize_epmc_study_zh(
    *,
    journal: str,
    pub_year: str,
    paper_title: str,
    abstract_text: str,
    pub_types: list[str],
    theme_zh: str,
    domain_guidance_zh: str,
    source_mode: str = "live",
    errors: list[str] | None = None,
) -> dict[str, Any]:
    """Localize Friday Europe PMC study into Chinese via optional LLM or structured bilingual framing.

    Any translated/generated text MUST pass ``assert_localized_copy_compliant`` (fail-closed).
    """
    fallback = _build_epmc_structured_zh_fallback(
        journal=journal,
        pub_year=pub_year,
        paper_title=paper_title,
        abstract_text=abstract_text,
        pub_types=pub_types,
        theme_zh=theme_zh,
        domain_guidance_zh=domain_guidance_zh,
    )

    if source_mode == "demo" or _resolve_llm_config() is None:
        assert_localized_copy_compliant(fallback, context="epmc_localized_zh")
        return fallback

    system_prompt = (
        "你是严谨的中文循证医学科普编辑。请将给定顶刊英文论文标题与摘要提炼为适合中文科普短视频展示的文案，"
        "严禁夸大疗效或出现“根治、包治百病、替代药物、停药、抗癌神药、100%治愈”等医疗违禁词，"
        "保留原文真实样本量、随访年限与风险比例数字，不虚构未提及结论。\n"
        "返回严格 JSON："
        '{"title_zh":"<=22字中文主标题","paper_title_zh":"<=45字论文中文标题",'
        '"summary_zh":"<=95字一句话中文核心发现","takeaway_zh":"<=110字循证日常参考",'
        '"key_points":[{"tag":"研究规模","text":"<=65字"},{"tag":"核心数据","text":"<=65字"},{"tag":"循证启示","text":"<=65字"}]}'
    )
    user_payload = {
        "journal": journal,
        "pub_year": pub_year,
        "theme_zh": theme_zh,
        "paper_title": paper_title,
        "abstract": abstract_text[:1800],
    }

    try:
        parsed = _call_optional_llm_json(system_prompt, user_payload)
    except Exception as exc:
        if errors is not None:
            errors.append(safe_api_error("epmc_llm_localize", exc))
        print(
            f"WARNING: {safe_api_error('epmc_llm_localize', exc)}; "
            "using structured Chinese bilingual framing.",
            file=sys.stderr,
            flush=True,
        )
        assert_localized_copy_compliant(fallback, context="epmc_localized_zh")
        return fallback

    if not isinstance(parsed, dict):
        assert_localized_copy_compliant(fallback, context="epmc_localized_zh")
        return fallback

    # Fail-closed compliance check on RAW LLM output before accepting or truncating!
    assert_localized_copy_compliant(parsed, context="epmc_llm_translation")

    title_zh = _clean_text(parsed.get("title_zh"))
    paper_title_zh = _clean_text(parsed.get("paper_title_zh"))
    summary_zh = _clean_text(parsed.get("summary_zh"))
    takeaway_zh = _clean_text(parsed.get("takeaway_zh")) or summary_zh
    raw_points = parsed.get("key_points")

    clean_points: list[dict[str, str]] = []
    if isinstance(raw_points, list):
        for idx, pt in enumerate(raw_points[:3], start=1):
            if isinstance(pt, dict):
                tag = _clean_text(pt.get("tag")) or f"要点 0{idx}"
                text = _clean_text(pt.get("text"))
                if text and _has_cjk(text):
                    clean_points.append({"tag": _truncate(tag, 14), "text": _truncate(text, 100)})

    if (
        title_zh and _has_cjk(title_zh)
        and summary_zh and _has_cjk(summary_zh)
        and len(clean_points) >= 2
    ):
        localized = {
            "title_zh": _truncate(title_zh, 30),
            "paper_title_zh": _truncate(paper_title_zh or title_zh, 96),
            "summary_zh": _truncate(summary_zh, 130),
            "key_points": clean_points[:3],
            "takeaway_zh": _truncate(takeaway_zh, 140),
            "localization_mode": "llm_zh",
        }
        assert_localized_copy_compliant(localized, context="epmc_llm_translation")
        return localized

    assert_localized_copy_compliant(fallback, context="epmc_localized_zh")
    return fallback


def build_friday_epmc_payload(
    *,
    market_date: str,
    previous: dict | None = None,
    seen_ids: set[str],
    source_mode: str = "live",
    epmc_fetcher: Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Select 1 unseen, high-quality top-journal paper from Europe PMC and build Chinese Friday payload."""
    fetcher = epmc_fetcher or fetch_europe_pmc_articles
    try:
        articles = fetcher()
    except Exception as exc:
        raise RuntimeError(safe_api_error("epmc_search", exc)) from None
    if not isinstance(articles, list) or not articles:
        raise RuntimeError("Europe PMC search returned zero articles")

    dedup_skipped = 0
    filtered_non_research = 0
    errors: list[str] = []
    eligible_candidates: list[tuple[int, int, dict[str, Any]]] = []

    for idx, art in enumerate(articles):
        if not isinstance(art, dict):
            continue
        pmid = _clean_text(str(art.get("pmid") or ""))
        if not pmid or not pmid.isdigit():
            continue
        history_id = f"pmid:{pmid}"
        if history_id in seen_ids:
            dedup_skipped += 1
            continue

        journal = _canonical_top_journal(art)
        if not journal:
            continue

        is_ok, quality_score, reason = is_eligible_epmc_research_article(art)
        if not is_ok:
            filtered_non_research += 1
            continue

        pub_year = _clean_text(str(art.get("pubYear") or ""))
        if not pub_year:
            first_date = _clean_text(str(art.get("firstPublicationDate") or ""))
            pub_year = first_date[:4] if len(first_date) >= 4 else ""
        if not pub_year:
            continue

        raw_title = _clean_text(art.get("title"))
        abstract_text = _clean_text(art.get("abstractText"))
        if not eligible(previous or {}, history_id, market_date, {"terms": evidence_words(abstract_text)}):
            continue
        candidate_text = f"{raw_title} {abstract_text}"
        if find_banned_medical_terms(candidate_text):
            errors.append(f"epmc_compliance_skip(PMID:{pmid})")
            continue

        eligible_candidates.append(
            (
                quality_score,
                -idx,  # Preserve Europe PMC publication-date descending order on ties
                {
                    "pmid": pmid,
                    "journal": journal,
                    "pub_year": pub_year,
                    "pub_date": _clean_text(str(art.get("firstPublicationDate") or pub_year)),
                    "pub_types": _extract_epmc_pub_types(art),
                    "paper_title": raw_title.rstrip("."),
                    "paper_title_zh": _clean_text(art.get("title_zh")) or "",
                    "author_string": _clean_text(art.get("authorString")) or "Peer-Reviewed Study",
                    "doi": _clean_text(art.get("doi")),
                    "abstract_text": abstract_text,
                    "summary_zh_override": _clean_text(art.get("summary_zh")) or "",
                    "key_points_override": art.get("key_points_zh"),
                    "quality_score": quality_score,
                },
            )
        )

    if not eligible_candidates:
        raise RuntimeError(
            "No eligible unseen top-journal original research paper found from Europe PMC "
            f"(candidates={len(articles)}, dedup_skipped={dedup_skipped}, "
            f"filtered_non_research={filtered_non_research})"
        )

    eligible_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    chosen = eligible_candidates[0][2]

    theme_zh, theme_headline, domain_guidance_zh = _classify_research_theme(
        f"{chosen['paper_title']} {chosen['abstract_text']}"
    )

    # Use pre-curated Chinese fields when explicitly provided (e.g. demo fixture), else run localization pipeline
    if (
        chosen["paper_title_zh"]
        and chosen["summary_zh_override"]
        and isinstance(chosen["key_points_override"], list)
        and len(chosen["key_points_override"]) >= 2
    ):
        localized = {
            "title_zh": chosen["paper_title_zh"],
            "paper_title_zh": chosen["paper_title_zh"],
            "summary_zh": chosen["summary_zh_override"],
            "key_points": chosen["key_points_override"][:3],
            "takeaway_zh": chosen["summary_zh_override"],
            "localization_mode": "preset_zh",
        }
        assert_localized_copy_compliant(localized, context="epmc_preset_zh")
    else:
        localized = localize_epmc_study_zh(
            journal=chosen["journal"],
            pub_year=chosen["pub_year"],
            paper_title=chosen["paper_title"],
            abstract_text=chosen["abstract_text"],
            pub_types=chosen["pub_types"],
            theme_zh=theme_zh,
            domain_guidance_zh=domain_guidance_zh,
            source_mode=source_mode,
            errors=errors,
        )

    meta = SLOT_METADATA["fri"]
    source_ref = f"{chosen['journal']} {chosen['pub_year']} · PMID:{chosen['pmid']}"

    payload: dict[str, Any] = {
        "schema_version": 1,
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "market_date": market_date,
        "source_mode": source_mode,
        "slot": "fri",
        "kind": meta["kind"],
        "column_badge": meta["column_badge"],
        "column_name_zh": meta["column_name_zh"],
        "category_zh": theme_zh,
        "history_id": f"pmid:{chosen['pmid']}",
        "title_zh": localized["title_zh"],
        "subtitle_zh": f"{chosen['journal']} ({chosen['pub_year']}) · {theme_headline}",
        "is_caution_metric": False,
        "hero_stat_label": f"顶刊循证 · {chosen['journal']}",
        "hero_stat_value": f"PMID:{chosen['pmid']}",
        "hero_stat_sub": f"发表于 {chosen['pub_date']} · 同行评审原创研究",
        "study": {
            "pmid": chosen["pmid"],
            "journal": chosen["journal"],
            "pub_year": chosen["pub_year"],
            "pub_date": chosen["pub_date"],
            "doi": chosen["doi"],
            "authors": _truncate(chosen["author_string"], 72),
            "paper_title": _truncate(chosen["paper_title"], 150),
            "paper_title_zh": _truncate(localized["paper_title_zh"], 110),
            "summary_zh": _truncate(localized["summary_zh"], 150),
            "key_points": localized["key_points"][:3],
            "theme_zh": theme_zh,
            "localization_mode": localized["localization_mode"],
        },
        "takeaway_zh": _truncate(localized["takeaway_zh"], 140),
        "cta_question_zh": f"关于这项 {chosen['journal']} {theme_zh}新研究，你的日常习惯达标了吗？",
        "source_name": f"Europe PMC · {chosen['journal']}",
        "source_ref": source_ref,
        "source_url": f"https://europepmc.org/article/MED/{chosen['pmid']}",
        "disclaimer": MEDICAL_DISCLAIMER,
        "source_terms": evidence_words(chosen["abstract_text"]),
        "epmc_meta": {
            "pmid": chosen["pmid"],
            "journal": chosen["journal"],
            "pub_year": chosen["pub_year"],
            "pub_types": chosen["pub_types"],
            "quality_score": chosen["quality_score"],
            "localization_mode": localized["localization_mode"],
            "candidates_scanned": len(articles),
            "dedup_skipped_count": dedup_skipped,
            "filtered_non_research_count": filtered_non_research,
        },
        "errors": errors,
    }
    payload["quality_gate"] = validate_medical_compliance(payload)
    return payload


# ---------------------------------------------------------------------------
# Slot 4: Sunday — US HHS/NIH ODPHP MyHealthfinder API v4 (filtered + localized)
# ---------------------------------------------------------------------------

def fetch_odphp_topic_list(*, timeout: float = 20.0) -> list[dict[str, Any]]:
    """Fetch all preventive health topic stubs via official ``itemlist.json?Type=topic``."""
    data = http_utils.get_json(
        MYHEALTHFINDER_ITEMLIST_URL,
        params={"Type": "topic"},
        timeout=timeout,
        user_agent=HEALTH_PLANET_USER_AGENT,
    )
    items = (((data or {}).get("Result") or {}).get("Items") or {}).get("Item")
    if not isinstance(items, list) or not items:
        raise ValueError("MyHealthfinder itemlist response missing Result.Items.Item list")
    return items


def fetch_odphp_topic_detail(topic_id: str, *, timeout: float = 20.0) -> dict[str, Any]:
    """Fetch detailed evidence-based sections via official ``topicsearch.json?TopicId=<id>``."""
    data = http_utils.get_json(
        MYHEALTHFINDER_TOPIC_URL,
        params={"TopicId": str(topic_id).strip()},
        timeout=timeout,
        user_agent=HEALTH_PLANET_USER_AGENT,
    )
    resources = (((data or {}).get("Result") or {}).get("Resources") or {}).get("Resource")
    if not isinstance(resources, list) or not resources or not isinstance(resources[0], dict):
        raise ValueError(f"MyHealthfinder topicsearch response missing Resource for TopicId={topic_id}")
    return resources[0]


def is_suitable_odphp_topic(topic_id: str, title: str = "") -> bool:
    """Filter out US-insurance workflows, violence/drug hotlines, and non-universal topics."""
    tid = _clean_text(str(topic_id or ""))
    if not tid or tid in ODPHP_EXCLUDED_TOPIC_IDS:
        return False
    cleaned_title = _clean_text(title)
    if cleaned_title and ODPHP_EXCLUDED_TITLE_RE.search(cleaned_title):
        return False
    return True


def filter_odphp_topics(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Apply blacklist/whitelist filtering to MyHealthfinder topics, returning (eligible, excluded_count)."""
    eligible: list[dict[str, Any]] = []
    excluded = 0
    seen_tids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        tid = _clean_text(str(item.get("Id") or ""))
        title = _clean_text(item.get("Title") or "")
        if not tid or tid in seen_tids:
            continue
        seen_tids.add(tid)
        if not is_suitable_odphp_topic(tid, title):
            excluded += 1
            continue
        eligible.append(item)
    return eligible, excluded


def _extract_odphp_three_actions(resource: dict[str, Any]) -> list[dict[str, str]]:
    """Extract 3 concise, evidence-based preventive action items from MyHealthfinder sections."""
    if isinstance(resource.get("actions_zh"), list) and len(resource["actions_zh"]) == 3:
        return [
            {
                "step": f"0{idx}",
                "headline": _truncate(str(a["headline"]), 44),
                "detail": _truncate(str(a["detail"]), 110),
            }
            for idx, a in enumerate(resource["actions_zh"], start=1)
        ]

    sections_raw = ((resource.get("Sections") or {}).get("section")) or []
    if isinstance(sections_raw, dict):
        sections_raw = [sections_raw]

    take_action_sections = [
        s for s in sections_raw
        if isinstance(s, dict) and str(s.get("Title") or "").strip().lower().startswith("take action")
    ]
    overview_sections = [
        s for s in sections_raw
        if isinstance(s, dict) and s not in take_action_sections
    ]

    extracted: list[dict[str, str]] = []
    seen_texts: set[str] = set()

    def _add_action(headline: str, detail: str) -> None:
        h = _truncate(headline, 46)
        d = _truncate(detail, 118)
        key = d.lower()[:40]
        if not h or not d or len(d) < 12 or key in seen_texts:
            return
        seen_texts.add(key)
        extracted.append({"step": f"0{len(extracted) + 1}", "headline": h, "detail": d})

    # Pass 1: Extract distinct Take Action sections
    for sec in take_action_sections:
        if len(extracted) >= 3:
            break
        sec_title = _clean_text(sec.get("Title") or "")
        short_title = re.sub(r"^Take Action\s*:\s*", "", sec_title, flags=re.IGNORECASE).strip()
        if not short_title or "call 911" in short_title.lower() or "cost" in short_title.lower() or "insurance" in short_title.lower():
            continue
        content = str(sec.get("Content") or "")
        lis = [_clean_text(m) for m in _LI_RE.findall(content)]
        lis = [x for x in lis if 12 <= len(x) <= 220 and "affordable care" not in x.lower() and "medicare" not in x.lower()]
        ps = [_clean_text(m) for m in _P_RE.findall(content)]
        ps = [x for x in ps if 18 <= len(x) <= 260 and "affordable care" not in x.lower() and "medicare" not in x.lower()]
        detail = lis[0] if lis else (ps[0] if ps else "")
        if detail:
            _add_action(short_title, detail)

    # Pass 2: Extract concise <li> bullets from Overview / remaining sections
    if len(extracted) < 3:
        for sec in overview_sections + take_action_sections:
            if len(extracted) >= 3:
                break
            content = str(sec.get("Content") or "")
            for raw_li in _LI_RE.findall(content):
                if len(extracted) >= 3:
                    break
                text = _clean_text(raw_li)
                if len(text) < 14 or "affordable care" in text.lower() or "medicare" in text.lower():
                    continue
                if ":" in text and len(text.split(":", 1)[0]) <= 36:
                    h, d = text.split(":", 1)
                    _add_action(h.strip(), d.strip())
                else:
                    _add_action(f"行动要点 {len(extracted) + 1}", text)

    # Pass 3: Fallback to <h4> + <p> pairs across all sections
    if len(extracted) < 3:
        for sec in sections_raw:
            if len(extracted) >= 3:
                break
            content = str(sec.get("Content") or "")
            h4s = [_clean_text(m) for m in _H4_RE.findall(content) if _clean_text(m)]
            ps = [_clean_text(m) for m in _P_RE.findall(content) if len(_clean_text(m)) >= 20]
            for idx, p_text in enumerate(ps):
                if len(extracted) >= 3:
                    break
                heading = h4s[idx] if idx < len(h4s) else _clean_text(sec.get("Title") or f"预防要点 {len(extracted) + 1}")
                _add_action(heading, p_text)

    if len(extracted) < 3:
        raise ValueError(f"Could not extract 3 distinct action items for topic {resource.get('Id')}")

    return extracted[:3]


def _classify_odphp_action_tag_zh(headline: str, detail: str, step_idx: int) -> str:
    combined = f"{headline} {detail}".lower()
    if any(k in combined for k in ("sign", "symptom", "warning")):
        return "识别早期预警信号"
    if any(k in combined for k in ("know your number", "check", "screen", "test", "every year", "regular")):
        return "定期筛查与指标监测"
    if any(k in combined for k in ("doctor", "nurse", "ask ", "talk ", "family history", "discuss")):
        return "就诊沟通与风险评估"
    if any(k in combined for k in ("food", "eat", "sodium", "salt", "calcium", "diet", "fruit", "vegetable", "water")):
        return "优化日常饮食结构"
    if any(k in combined for k in ("active", "exercise", "walk", "physical", "move", "strength", "balance")):
        return "坚持规律身体活动"
    if any(k in combined for k in ("sleep", "stress", "smoke", "tobacco", "alcohol", "weight", "sunscreen", "vaccine", "flu")):
        return "养成科学防护习惯"
    defaults = ("核心监测要点", "日常习惯优化", "主动体检沟通")
    return defaults[(step_idx - 1) % len(defaults)]


def _build_odphp_structured_zh_fallback(
    *,
    title_zh: str,
    category_zh: str,
    en_title: str,
    raw_actions: list[dict[str, str]],
) -> dict[str, Any]:
    """Zero-LLM-key structured Chinese framing + concise bilingual cues for Sunday ODPHP checklist."""
    localized_actions: list[dict[str, str]] = []
    used_tags: set[str] = set()
    for idx, act in enumerate(raw_actions[:3], start=1):
        h = _clean_text(act.get("headline") or "")
        d = _clean_text(act.get("detail") or "")
        if _has_cjk(h) and _has_cjk(d):
            localized_actions.append({"step": f"0{idx}", "headline": _truncate(h, 44), "detail": _truncate(d, 110)})
        else:
            zh_tag = _classify_odphp_action_tag_zh(h, d, idx)
            if zh_tag in used_tags:
                zh_tag = f"{category_zh}要点 {idx}"
            used_tags.add(zh_tag)
            short_h = _truncate(h, 24) if h and not _has_cjk(h) else ""
            headline_zh = f"{zh_tag} · {short_h}" if short_h else zh_tag
            detail_zh = f"【{category_zh} · 循证双语】{_truncate(d, 64)}"
            localized_actions.append(
                {
                    "step": f"0{idx}",
                    "headline": _truncate(headline_zh, 42),
                    "detail": _truncate(detail_zh, 108),
                }
            )

    takeaway_zh = (
        f"美国卫生部 ODPHP 循证建议：围绕「{title_zh}」落实以上 3 条核对要点，"
        "并结合自身年龄与家族史在体检时咨询专业医生。"
    )
    return {
        "title_zh": title_zh,
        "actions": localized_actions,
        "takeaway_zh": _truncate(takeaway_zh, 140),
        "localization_mode": "structured_zh_bilingual",
    }


def localize_odphp_checklist_zh(
    *,
    topic_id: str,
    en_title: str,
    title_zh: str,
    category_zh: str,
    raw_actions: list[dict[str, str]],
    source_mode: str = "live",
    errors: list[str] | None = None,
) -> dict[str, Any]:
    """Localize Sunday ODPHP checklist into Chinese via optional LLM or structured bilingual framing.

    Any translated/generated text MUST pass ``assert_localized_copy_compliant`` (fail-closed).
    """
    # If all 3 actions are already Chinese (e.g. demo fixture), keep and compliance-check
    if all(_has_cjk(a.get("headline", "")) and _has_cjk(a.get("detail", "")) for a in raw_actions[:3]):
        preset = {
            "title_zh": title_zh,
            "actions": raw_actions[:3],
            "takeaway_zh": (
                f"美国卫生部 ODPHP 循证建议：围绕「{title_zh}」落实以上 3 条核对要点，"
                "并结合个人年龄与家族史在体检时与医生沟通。"
            ),
            "localization_mode": "preset_zh",
        }
        assert_localized_copy_compliant(preset, context="odphp_preset_zh")
        return preset

    fallback = _build_odphp_structured_zh_fallback(
        title_zh=title_zh,
        category_zh=category_zh,
        en_title=en_title,
        raw_actions=raw_actions,
    )

    if source_mode == "demo" or _resolve_llm_config() is None:
        assert_localized_copy_compliant(fallback, context="odphp_localized_zh")
        return fallback

    system_prompt = (
        "你是严谨的中文公共卫生科普编辑。请将美国卫生部 ODPHP MyHealthfinder 的英文预防行动要点"
        "准确翻译并提炼为适合中文健康科普短视频的 3 条清晰中文行动清单。\n"
        "要求：严禁夸大疗效或出现“根治、包治百病、替代药物、停药、抗癌神药、无需就医”等医疗违禁词，"
        "去除纯美国医保/热线本地细节，保留普适体检年龄、频次与生活习惯要点。\n"
        "返回严格 JSON："
        '{"title_zh":"<=18字中文清单标题","takeaway_zh":"<=105字中文预防提示",'
        '"actions":[{"headline":"<=16字","detail":"<=62字"},{"headline":"<=16字","detail":"<=62字"},{"headline":"<=16字","detail":"<=62字"}]}'
    )
    user_payload = {
        "topic_id": topic_id,
        "title_en": en_title,
        "suggested_title_zh": title_zh,
        "category_zh": category_zh,
        "actions_en": raw_actions[:3],
    }

    try:
        parsed = _call_optional_llm_json(system_prompt, user_payload)
    except Exception as exc:
        if errors is not None:
            errors.append(safe_api_error("odphp_llm_localize", exc))
        print(
            f"WARNING: {safe_api_error('odphp_llm_localize', exc)}; "
            "using structured Chinese bilingual framing.",
            file=sys.stderr,
            flush=True,
        )
        assert_localized_copy_compliant(fallback, context="odphp_localized_zh")
        return fallback

    if not isinstance(parsed, dict):
        assert_localized_copy_compliant(fallback, context="odphp_localized_zh")
        return fallback

    # Fail-closed compliance check on RAW LLM output!
    assert_localized_copy_compliant(parsed, context="odphp_llm_translation")

    raw_loc_actions = parsed.get("actions")
    clean_actions: list[dict[str, str]] = []
    if isinstance(raw_loc_actions, list) and len(raw_loc_actions) >= 3:
        for idx, act in enumerate(raw_loc_actions[:3], start=1):
            if isinstance(act, dict):
                h = _clean_text(act.get("headline"))
                d = _clean_text(act.get("detail"))
                if h and d and _has_cjk(h) and _has_cjk(d):
                    clean_actions.append(
                        {"step": f"0{idx}", "headline": _truncate(h, 44), "detail": _truncate(d, 108)}
                    )

    if len(clean_actions) == 3:
        loc_title = _clean_text(parsed.get("title_zh"))
        loc_takeaway = _clean_text(parsed.get("takeaway_zh"))
        localized = {
            "title_zh": _truncate(loc_title if loc_title and _has_cjk(loc_title) else title_zh, 26),
            "actions": clean_actions,
            "takeaway_zh": _truncate(
                loc_takeaway if loc_takeaway and _has_cjk(loc_takeaway) else fallback["takeaway_zh"],
                140,
            ),
            "localization_mode": "llm_zh",
        }
        assert_localized_copy_compliant(localized, context="odphp_llm_translation")
        return localized

    assert_localized_copy_compliant(fallback, context="odphp_localized_zh")
    return fallback


def _format_odphp_last_update(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.isdigit():
        try:
            dt = datetime.fromtimestamp(int(text), tz=timezone.utc)
            if 2015 <= dt.year <= 2035:
                return dt.date().isoformat()
        except (OverflowError, OSError, ValueError):
            pass
    return ""


def build_sunday_odphp_payload(
    *,
    market_date: str,
    previous: dict | None = None,
    seen_ids: set[str],
    source_mode: str = "live",
    list_fetcher: Callable[[], list[dict[str, Any]]] | None = None,
    detail_fetcher: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Select 1 unseen, blacklist-filtered ODPHP MyHealthfinder topic and localize 3 actions."""
    fetch_list = list_fetcher or fetch_odphp_topic_list
    fetch_detail = detail_fetcher or fetch_odphp_topic_detail

    try:
        raw_items = fetch_list()
    except Exception as exc:
        raise RuntimeError(safe_api_error("odphp_topic_list", exc)) from None
    if not raw_items:
        raise RuntimeError("MyHealthfinder returned zero preventive topics")

    eligible_items, filtered_out_count = filter_odphp_topics(raw_items)
    if not eligible_items:
        raise RuntimeError(
            f"All {len(raw_items)} MyHealthfinder topics were excluded by channel suitability filter"
        )

    by_id: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []
    for item in eligible_items:
        tid = _clean_text(str(item.get("Id") or ""))
        if tid and tid not in by_id:
            by_id[tid] = item
            ordered_ids.append(tid)

    # Prioritize curated universal screening & lifestyle topics first, then other non-blacklisted topics
    prioritized_ids: list[str] = [tid for tid in ODPHP_PRIORITY_TOPICS if tid in by_id]
    prioritized_ids.extend(tid for tid in ordered_ids if tid not in ODPHP_PRIORITY_TOPICS)

    unseen_ids = [tid for tid in prioritized_ids if f"odphp:{tid}" not in seen_ids]
    if not unseen_ids:
        raise RuntimeError(
            f"MyHealthfinder 普适预防主题已耗尽：全部 {len(prioritized_ids)} 个适配主题均已发布于 history/{CHANNEL_SLUG}.json，"
            "请检查新主题或扩展周日清单库。"
        )

    errors: list[str] = []
    chosen_resource: dict[str, Any] | None = None
    chosen_actions: list[dict[str, str]] | None = None
    chosen_tid = ""

    for tid in unseen_ids[:20]:
        try:
            resource = fetch_detail(tid)
            res_title = _clean_text(resource.get("Title") or by_id[tid].get("Title") or "")
            if not is_suitable_odphp_topic(tid, res_title):
                filtered_out_count += 1
                continue
            actions = _extract_odphp_three_actions(resource)
            if find_banned_medical_terms({"title": res_title, "actions": actions}):
                errors.append(f"odphp_compliance_skip(topic={tid})")
                continue
            terms = evidence_words(" ".join(a["detail"] for a in actions))
            if not eligible(previous or {}, f"odphp:{tid}", market_date, {"terms": terms}):
                continue
            chosen_resource = resource
            chosen_actions = actions
            chosen_tid = tid
            break
        except Exception as exc:
            errors.append(safe_api_error("odphp_detail", exc))

    if chosen_resource is None or chosen_actions is None:
        raise RuntimeError(f"Failed to load a valid unseen MyHealthfinder topic: {'; '.join(errors[:5])}")

    en_title = _clean_text(chosen_resource.get("Title") or by_id[chosen_tid].get("Title") or "")
    localized_meta = ODPHP_PRIORITY_TOPICS.get(chosen_tid, {})
    base_title_zh = (
        _clean_text(chosen_resource.get("title_zh"))
        or localized_meta.get("title_zh")
        or f"循证预防清单：{_truncate(en_title, 26)}"
    )
    category_zh = _clean_text(chosen_resource.get("category_zh")) or localized_meta.get("category_zh") or "体检预防"
    last_updated = _format_odphp_last_update(chosen_resource.get("LastUpdate"))
    accessible_url = _clean_text(chosen_resource.get("AccessibleVersion")) or "https://odphp.health.gov/myhealthfinder"

    localized = localize_odphp_checklist_zh(
        topic_id=chosen_tid,
        en_title=en_title,
        title_zh=base_title_zh,
        category_zh=category_zh,
        raw_actions=chosen_actions,
        source_mode=source_mode,
        errors=errors,
    )
    title_zh = localized["title_zh"]
    final_actions = localized["actions"]
    takeaway_zh = _clean_text(chosen_resource.get("takeaway_zh")) or localized["takeaway_zh"]

    meta = SLOT_METADATA["sun"]
    update_suffix = f" · 更新 {last_updated}" if last_updated else ""
    payload: dict[str, Any] = {
        "schema_version": 1,
        "channel": CHANNEL_SLUG,
        "channel_name": CHANNEL_NAME,
        "market_date": market_date,
        "source_mode": source_mode,
        "slot": "sun",
        "kind": meta["kind"],
        "column_badge": meta["column_badge"],
        "column_name_zh": meta["column_name_zh"],
        "category_zh": category_zh,
        "history_id": f"odphp:{chosen_tid}",
        "title_zh": title_zh,
        "subtitle_zh": f"美国卫生部循证指南 · {_truncate(en_title, 44)}",
        "is_caution_metric": False,
        "hero_stat_label": "官方循证清单 · 3 条核心行动",
        "hero_stat_value": f"Topic #{chosen_tid}",
        "hero_stat_sub": f"美国卫生部 ODPHP MyHealthfinder{update_suffix}",
        "checklist": {
            "topic_id": chosen_tid,
            "title_en": en_title,
            "title_zh": title_zh,
            "category_zh": category_zh,
            "last_updated": last_updated,
            "localization_mode": localized["localization_mode"],
            "actions": final_actions,
        },
        "takeaway_zh": takeaway_zh,
        "cta_question_zh": f"这 3 条「{title_zh}」行动要点，你已经做到几条？",
        "source_name": "NIH ODPHP",
        "source_ref": f"NIH ODPHP MyHealthfinder · Topic #{chosen_tid}",
        "source_url": accessible_url,
        "disclaimer": MEDICAL_DISCLAIMER,
        "source_terms": terms,
        "odphp_meta": {
            "topic_id": chosen_tid,
            "last_updated": last_updated,
            "localization_mode": localized["localization_mode"],
            "catalog_size": len(prioritized_ids),
            "filtered_out_count": filtered_out_count,
            "dedup_skipped_count": len(prioritized_ids) - len(unseen_ids),
        },
        "errors": errors,
    }
    payload["quality_gate"] = validate_medical_compliance(payload)
    return payload


# ---------------------------------------------------------------------------
# Offline deterministic demo fixtures (all 4 slots)
# ---------------------------------------------------------------------------

def _demo_who_rows_for_life_expectancy() -> list[dict[str, Any]]:
    sample_2023 = {
        "JPN": 83.9, "CHE": 83.8, "KOR": 83.6, "SGP": 83.5, "ESP": 83.4,
        "AUS": 83.2, "ITA": 83.1, "NOR": 83.0, "SWE": 82.9, "FRA": 82.6,
        "CAN": 81.8, "DEU": 80.9, "GBR": 81.1, "CHN": 78.6, "USA": 77.5,
        "BRA": 75.8, "MEX": 75.1, "THA": 76.4, "VNM": 74.6, "IND": 71.8,
        "IDN": 71.1, "ZAF": 66.1, "NGA": 63.4,
    }
    rows: list[dict[str, Any]] = []
    for iso3, val in sample_2023.items():
        rows.append(
            {
                "IndicatorCode": "WHOSIS_000001",
                "SpatialDimType": "COUNTRY",
                "SpatialDim": iso3,
                "TimeDim": 2023,
                "Dim1Type": "SEX",
                "Dim1": "SEX_BTSX",
                "Dim2": None,
                "NumericValue": val,
            }
        )
        rows.append(
            {
                "IndicatorCode": "WHOSIS_000001",
                "SpatialDimType": "COUNTRY",
                "SpatialDim": iso3,
                "TimeDim": 2013,
                "Dim1Type": "SEX",
                "Dim1": "SEX_BTSX",
                "Dim2": None,
                "NumericValue": round(val - 2.1, 1),
            }
        )
    return rows


def _demo_epmc_articles() -> list[dict[str, Any]]:
    return [
        {
            "pmid": "39910428",
            "title": "Regular sleep-wake timing and incident cardiovascular events: a prospective cohort study of 88,000 adults",
            "title_zh": "规律入睡时间比单纯睡够时长更能守护心血管？",
            "journalTitle": "BMJ",
            "pubYear": "2026",
            "firstPublicationDate": "2026-11-18",
            "authorString": "Zhang L, Patel R, Lindholm K, et al.",
            "doi": "10.1136/bmj-2026-081204",
            "pubTypeList": {"pubType": ["Journal Article", "Observational Study"]},
            "abstractText": (
                "OBJECTIVE: To evaluate whether day-to-day sleep timing regularity is independently associated "
                "with major cardiovascular events beyond total sleep duration. "
                "METHODS: Prospective cohort of 88,412 adults wearing wrist accelerometers for 7 days with 8.2 years follow-up. "
                "RESULTS: Participants in the highest sleep-regularity quintile showed a 22% lower risk of major adverse "
                "cardiovascular events compared with irregular sleepers, even among those sleeping 7-8 hours nightly. "
                "CONCLUSIONS: Maintaining consistent bedtime and wake-up schedules is an independent, modifiable lifestyle "
                "factor linked to better cardiometabolic health."
            ),
            "summary_zh": "追踪 8.8 万名成年人 8.2 年发现：在同等睡眠时长下，作息最规律人群的心血管事件风险较不规律者低约 22%。",
            "key_points_zh": [
                {"tag": "研究规模", "text": "前瞻性队列追踪 88,412 名成年人，佩戴腕式加速度计连续监测并随访 8.2 年。"},
                {"tag": "核心数据", "text": "即使每晚都睡满 7–8 小时，作息最规律组比入睡时间大幅波动组心血管风险低 22%。"},
                {"tag": "循证启示", "text": "周末尽量避免大幅「报复性熬夜与补觉」，固定起床时间是容易落地的节律锚点。"},
            ],
        }
    ]


def _demo_odphp_list_and_detail() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    items = [
        {"Id": "533", "Title": "Get Your Blood Pressure Checked", "Type": "Topic"},
        {"Id": "25", "Title": "Keep Your Heart Healthy", "Type": "Topic"},
        {"Id": "30533", "Title": "Get Enough Sleep", "Type": "Topic"},
    ]
    details = {
        "533": {
            "Id": "533",
            "Title": "Get Your Blood Pressure Checked",
            "title_zh": "定期血压监测循证清单",
            "category_zh": "血压体检",
            "LastUpdate": "1789580549",
            "AccessibleVersion": "https://odphp.health.gov/myhealthfinder/doctor-visits/screening-tests/get-your-blood-pressure-checked",
            "actions_zh": [
                {
                    "headline": "明确体检频次与基线",
                    "detail": "18–39 岁血压正常且无高危因素者每 3–5 年复查；40 岁及以上或高危人群建议每年至少测 1 次。",
                },
                {
                    "headline": "掌握正确静息测量姿势",
                    "detail": "测前静坐 5 分钟、30 分钟内避免咖啡与剧烈运动；坐姿靠背、双脚平放地面、袖带与心脏平齐。",
                },
                {
                    "headline": "记录读数并带去复诊",
                    "detail": "家庭自测时连续记录早晚读数，若收缩压反复 ≥ 130 或舒张压 ≥ 80 mmHg，及时携记录咨询医生。",
                },
            ],
            "takeaway_zh": "高血压早期通常没有明显不适，规范自测与按年龄定期筛查是最可靠的心血管早防习惯。",
        }
    }
    return items, details


def build_demo_payload(
    *,
    slot_arg: str = "auto",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a 100% offline deterministic demo payload for any of the 4 weekday slots."""
    current = resolve_toronto_now(now)
    market_date = current.date().isoformat()
    slot = resolve_slot(slot_arg, now=current, strict_schedule=False)

    if slot == "mon":
        return build_monday_who_payload(
            market_date=market_date,
            seen_ids=set(),
            source_mode="demo",
            who_fetcher=lambda _code: _demo_who_rows_for_life_expectancy(),
        )
    if slot == "wed":
        return build_wednesday_usda_payload(
            market_date=market_date,
            seen_ids=set(),
            source_mode="demo",
            usda_api_key="",
        )
    if slot == "fri":
        return build_friday_epmc_payload(
            market_date=market_date,
            seen_ids=set(),
            source_mode="demo",
            epmc_fetcher=_demo_epmc_articles,
        )
    items, details = _demo_odphp_list_and_detail()
    return build_sunday_odphp_payload(
        market_date=market_date,
        seen_ids=set(),
        source_mode="demo",
        list_fetcher=lambda: items,
        detail_fetcher=lambda tid: details[tid],
    )


def build_live_payload(
    *,
    slot_arg: str = "auto",
    history_data: dict[str, Any] | None = None,
    now: datetime | None = None,
    strict_schedule: bool = False,
) -> dict[str, Any]:
    """Fetch live authoritative health data for the resolved weekday slot."""
    current = resolve_toronto_now(now)
    market_date = current.date().isoformat()
    slot = resolve_slot(slot_arg, now=current, strict_schedule=strict_schedule)
    entries = (history_data or {}).get("entries", {})
    # Retain legacy keys without evidence. Expiry alone never proves a change.
    seen = {key for key, entry in entries.items()
            if not cooled(entry, market_date) or not entry.get("meta", {}).get("evidence")}
    if slot == "wed":
        while True:
            payload = build_wednesday_usda_payload(
                market_date=market_date, seen_ids=seen, history_data=history_data, source_mode="live")
            key = payload["history_id"]
            if key in seen:
                raise RuntimeError("Repeated excluded candidate")
            if eligible(entries, key, market_date, evidence(payload)):
                return payload
            seen.add(key)

    builder = {"mon": build_monday_who_payload, "fri": build_friday_epmc_payload,
               "sun": build_sunday_odphp_payload}[slot]
    return builder(market_date=market_date, seen_ids=seen, source_mode="live", previous=entries)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch evidence-based health data for health-planet (健康星球, Mon/Wed/Fri/Sun)."
    )
    parser.add_argument(
        "--slot",
        default="auto",
        choices=("auto", "mon", "wed", "fri", "sun"),
        help="Weekday column slot override (auto routes Mon=WHO, Wed=USDA, Fri=EuropePMC, Sun=ODPHP).",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Path to write latest_data.json.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Use offline deterministic fixture for the selected slot (no network or upload-state writes).",
    )
    parser.add_argument(
        "--date",
        default="",
        help="Optional ISO date (YYYY-MM-DD) in America/Toronto for deterministic testing.",
    )
    parser.add_argument(
        "--history-file",
        default="",
        help="Optional local JSON file for retained evidence instead of upload-state branch.",
    )
    parser.add_argument(
        "--no-history",
        action="store_true",
        help="Skip reading/writing HistoryStore (useful for local dry runs).",
    )
    parser.add_argument(
        "--strict-schedule",
        action="store_true",
        help="Fail when --slot auto is invoked on an off-schedule weekday (Tue/Thu/Sat).",
    )
    args = parser.parse_args(argv)

    now_dt: datetime | None = None
    if args.date.strip():
        target = date.fromisoformat(args.date.strip())
        now_dt = datetime(target.year, target.month, target.day, 19, 0, tzinfo=CHANNEL_TZ)

    history_file = Path(args.history_file) if args.history_file.strip() else None

    if args.demo:
        payload = build_demo_payload(slot_arg=args.slot, now=now_dt)
    else:
        history_data: dict[str, Any] | None = None
        if not args.no_history:
            history_data = load_history(history_file=history_file, now=now_dt)

        payload = build_live_payload(
            slot_arg=args.slot,
            history_data=history_data,
            now=now_dt,
            strict_schedule=args.strict_schedule,
        )

    # Final fail-closed compliance verification before persisting output JSON
    payload["quality_gate"] = validate_medical_compliance(payload)

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    if not args.demo and not args.no_history:
        stage_pending_records(payload, output_path.parent)

    print(
        f"Wrote {output_path} (date={payload['market_date']}, slot={payload['slot']}, "
        f"kind={payload['kind']}, history_id={payload['history_id']!r}, "
        f"source={payload['source_ref']!r}, gate=pass)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
