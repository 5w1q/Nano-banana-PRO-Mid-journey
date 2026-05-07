from app.config import get_settings
from app.models.job import ProviderKind
from app.services.providers.base import ImageProvider
from app.services.providers.midjourney import MidjourneyHttpProvider
from app.services.providers.midjourney_legacy import MidjourneyLegacyHttpProvider
from app.services.providers.mock import MockProvider
from app.services.providers.nano import NanoHttpProvider
from app.services.providers.nano_grsai import GrsaiNanoProvider
from app.services.providers.nano_lcon_gemini import NanoLiteLconProvider, NanoMaxLconProvider
from app.services.providers.gpt_image_2 import GptImage2Provider


def get_provider(kind: ProviderKind) -> ImageProvider:
    s = get_settings()
    if kind == ProviderKind.nano:
        if s.provider_mode_nano == "mock":
            return MockProvider(ProviderKind.nano)
        if s.provider_mode_nano == "grsai":
            return GrsaiNanoProvider()
        if (s.provider_mode_nano or "").strip().lower() == "lcon":
            return NanoLiteLconProvider()
        return NanoHttpProvider()
    if kind == ProviderKind.nano_max:
        if s.provider_mode_nano_max == "mock":
            return MockProvider(ProviderKind.nano_max)
        if (s.provider_mode_nano_max or "").strip().lower() == "grsai":
            return GrsaiNanoProvider(max_mode=True)
        return NanoMaxLconProvider()
    if kind == ProviderKind.midjourney:
        if s.provider_mode_mj == "mock":
            return MockProvider(ProviderKind.midjourney)
        if s.provider_mode_mj == "midapi":
            return MidjourneyHttpProvider()
        return MidjourneyLegacyHttpProvider()
    if kind == ProviderKind.gpt_image_2:
        if (s.provider_mode_gpt_image_2 or "").strip().lower() == "mock":
            return MockProvider(ProviderKind.gpt_image_2)
        return GptImage2Provider()
    if kind == ProviderKind.gpt_image_2_max:
        if (s.provider_mode_gpt_image_2_max or "").strip().lower() == "mock":
            return MockProvider(ProviderKind.gpt_image_2_max)
        return GptImage2Provider(max_mode=True)
    raise ValueError(kind)
