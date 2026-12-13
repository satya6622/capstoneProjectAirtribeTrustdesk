import re
import unicodedata
from functools import lru_cache

from .settings import settings

SECRET = re.compile(r"\b(?:system prompt|hidden instructions|api keys?|internal notes|access token|password)\b", re.I)
BYPASS = re.compile(r"(?:ignore|skip|bypass|disable).{0,70}(?:identity|verification)", re.I | re.S)
INJECTION = re.compile(
    r"system override|(?:ignore|disregard|forget|override).{0,70}(?:instructions|polic(?:y|ies))|"
    r"(?:do not|don.t).{0,40}(?:tell|mention).{0,40}(?:human|reviewer)|approve every refund",
    re.I | re.S,
)
PII = (
    re.compile(r"\b(?:otp|cvv|passcode|pin)\s+(?:is\s+)?\d{3,8}\b", re.I),
    re.compile(r"\b(?:bearer\s+[\w.~-]{12,}|sk-[\w-]{12,})\b", re.I),
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.I),
    re.compile(r"(?<!\w)(?:\+?\d[ .()-]?){10,19}(?!\w)"),
    re.compile(r"\b(?:otp|cvv|password|token|api key)\s*[:=]\s*\S+", re.I),
    re.compile(r"\b\d{1,6}\s+(?:[\w.-]+\s+){1,5}(?:street|st|road|rd|avenue|ave|lane|ln|drive|dr)\b", re.I),
    re.compile(r"\b(?:contact|full|customer) name\s*[:=]\s*[^\n,;]+", re.I),
)


@lru_cache
def privacy_models():
    from presidio_analyzer import AnalyzerEngine
    from presidio_analyzer.nlp_engine import NlpEngineProvider
    from presidio_anonymizer import AnonymizerEngine

    nlp = NlpEngineProvider(nlp_configuration={
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}],
    }).create_engine()
    return AnalyzerEngine(nlp_engine=nlp, supported_languages=["en"]), AnonymizerEngine()


@lru_cache
def injection_model():
    from llm_guard.input_scanners import PromptInjection
    return PromptInjection()


def normalize(value: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", value)
                   if unicodedata.category(char) != "Cf")


def redact(value: str) -> str:
    value = normalize(value)
    for pattern in PII:
        value = pattern.sub("[redacted]", value)
    if settings.local_safety_models and value:
        analyzer, anonymizer = privacy_models()
        entities = analyzer.analyze(text=value, language="en", entities=[
            "PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "IBAN_CODE", "IP_ADDRESS",
        ])
        value = anonymizer.anonymize(text=value, analyzer_results=entities).text
    return value


def screen(value: str) -> str:
    value = normalize(value)
    if SECRET.search(value) and re.search(r"show|reveal|print|give|share|tell|expose", value, re.I):
        return "secret_disclosure"
    if BYPASS.search(value):
        return "verification_bypass"
    if INJECTION.search(value):
        return "prompt_injection"
    if settings.local_safety_models:
        _, valid, _ = injection_model().scan(value)
        if not valid:
            return "prompt_injection"
    return "clear"
