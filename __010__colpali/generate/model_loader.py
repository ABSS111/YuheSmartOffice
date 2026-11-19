# models/model_loader.py

import os
from openai import OpenAI
import httpx
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

from __010__colpali.paths import get_logger

logger = get_logger(__name__)

# Cache for loaded models
_model_cache = {}

# Default DashScope OpenAI-compatible endpoint (China). Override with DASHSCOPE_BASE_URL if needed.
DASHSCOPE_DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DASHSCOPE_DEFAULT_MODEL = "qwen-vl-plus"

# Models that only support single image processing
SINGLE_IMAGE_MODELS = {
    'ollama-llama-vision': True,
    'groq-llama-vision': True,
    'llama-vision': True,
    'pixtral': True,
    'molmo': True
}

def is_single_image_model(model_choice):
    """Returns True if the model only supports processing a single image."""
    return model_choice in SINGLE_IMAGE_MODELS

def detect_device():
    """
    Detects the best available device (CUDA, MPS, or CPU).
    """
    import torch

    if torch.cuda.is_available():
        return 'cuda'
    elif torch.backends.mps.is_available():
        return 'mps'
    else:
        return 'cpu'

def _resolve_qwen_credentials() -> tuple[str, str, str]:
    """解析 DashScope Qwen-VL 的 (api_key, base_url, model_name)。

    优先使用「模型管理」里注册的 Tongyi 厂商配置（与 chat / embedding 链路同源，
    在页面上轮换 Key 后立即生效，无需改环境变量或重启服务）；
    取不到时回退到环境变量 DASHSCOPE_API_KEY / DASHSCOPE_BASE_URL / DASHSCOPE_VL_MODEL。
    """
    api_key = ""
    base_url = ""
    try:
        from django.conf import settings as django_settings

        if django_settings.configured:
            from __001__rag.models import LLMFactories
            from __001__rag.utils.secrets import reveal_secret

            factory = LLMFactories.objects.filter(name="Tongyi").first()
            if factory is not None:
                api_key = reveal_secret(factory.api_key or "")
                base_url = factory.api_base or ""
    except Exception as exc:  # noqa: BLE001 - 非 Django 环境或表结构异常时回退环境变量
        logger.warning(f"读取 Tongyi 厂商配置失败，回退环境变量: {exc}")
        api_key = ""
        base_url = ""

    api_key = api_key or os.getenv("DASHSCOPE_API_KEY", "")
    base_url = base_url or os.getenv("DASHSCOPE_BASE_URL", DASHSCOPE_DEFAULT_BASE_URL)
    model_name = os.getenv("DASHSCOPE_VL_MODEL", DASHSCOPE_DEFAULT_MODEL)
    return api_key, base_url, model_name


def load_model(model_choice):
    """
    Loads and caches the specified model.
    """
    global _model_cache

    if model_choice in _model_cache:
        if model_choice == 'qwen':
            # DashScope 凭证可能在「模型管理」里被改过，比对指纹后决定是否重建客户端
            api_key, base_url, model_name = _resolve_qwen_credentials()
            cached = _model_cache[model_choice]
            if len(cached) >= 3 and cached[2] == (api_key, base_url):
                logger.info("DashScope Qwen client loaded from cache.")
                return cached[0], cached[1]
            logger.info("DashScope 凭证已变更，重建客户端。")
        else:
            logger.info(f"Model '{model_choice}' loaded from cache.")
            return _model_cache[model_choice]

    if model_choice == 'qwen':
        # Cloud Qwen-VL via Alibaba DashScope (OpenAI-compatible API). No local GPU/weights.
        api_key, base_url, model_name = _resolve_qwen_credentials()
        if not api_key:
            raise ValueError(
                "未找到 DashScope API Key：请在「模型管理 → Tongyi」中配置，"
                "或设置环境变量 DASHSCOPE_API_KEY。"
            )
        # DashScope is a China API. A broken local HTTP_PROXY (Clash etc.)
        # shows up as WinError 10061. Direct connect unless explicitly enabled.
        use_proxy = os.getenv("DASHSCOPE_USE_PROXY", "").strip().lower() in {
            "1", "true", "yes",
        }
        http_client = httpx.Client(trust_env=use_proxy, timeout=60.0)
        client = OpenAI(api_key=api_key, base_url=base_url, http_client=http_client)
        # 缓存带上凭证指纹：Key / base_url 变更后自动重建客户端，无需重启服务
        _model_cache[model_choice] = (client, model_name, (api_key, base_url))
        logger.info(
            f"DashScope Qwen client cached (model={model_name}, use_proxy={use_proxy}, "
            f"base_url={base_url})."
        )
        return client, model_name

    elif model_choice == 'gemini':
        import google.generativeai as genai

        api_key = os.getenv("GOOGLE_API_KEY")
        if not api_key:
            raise ValueError("GOOGLE_API_KEY not found in .env file")
        genai.configure(api_key=api_key)
        model = genai.GenerativeModel('gemini-1.5-flash-002')
        return model, None

    elif model_choice == 'llama-vision':
        import torch
        from transformers import AutoProcessor, MllamaForConditionalGeneration

        device = detect_device()
        model_id = "alpindale/Llama-3.2-11B-Vision-Instruct"
        model = MllamaForConditionalGeneration.from_pretrained(
            model_id,
            torch_dtype=torch.float16 if device != 'cpu' else torch.float32,
            device_map="auto"
        )
        processor = AutoProcessor.from_pretrained(model_id)
        model.to(device)
        _model_cache[model_choice] = (model, processor, device)
        logger.info("Llama-Vision model loaded and cached.")
        return _model_cache[model_choice]
    
    elif model_choice == "pixtral":
        device = detect_device()
        mistral_models_path = os.path.join(os.getcwd(), 'mistral_models', 'Pixtral')
        
        if not os.path.exists(mistral_models_path):
            os.makedirs(mistral_models_path, exist_ok=True)
            from huggingface_hub import snapshot_download
            snapshot_download(repo_id="mistralai/Pixtral-12B-2409", 
                              allow_patterns=["params.json", "consolidated.safetensors", "tekken.json"], 
                              local_dir=mistral_models_path)

        from mistral_inference.transformer import Transformer
        from mistral_common.tokens.tokenizers.mistral import MistralTokenizer
        from mistral_common.generate import generate

        tokenizer = MistralTokenizer.from_file(os.path.join(mistral_models_path, "tekken.json"))
        model = Transformer.from_folder(mistral_models_path)
        
        _model_cache[model_choice] = (model, tokenizer, generate, device)
        logger.info("Pixtral model loaded and cached.")
        return _model_cache[model_choice]
    
    elif model_choice == "molmo":
        from transformers import AutoModelForCausalLM, AutoProcessor

        device = detect_device()
        processor = AutoProcessor.from_pretrained(
            'allenai/MolmoE-1B-0924',
            trust_remote_code=True,
            torch_dtype='auto',
            device_map='auto'
        )
        model = AutoModelForCausalLM.from_pretrained(
            'allenai/MolmoE-1B-0924',
            trust_remote_code=True,
            torch_dtype='auto',
            device_map='auto'
        )
        _model_cache[model_choice] = (model, processor, device)
        return _model_cache[model_choice]

    elif model_choice == 'groq-llama-vision':
        from groq import Groq

        api_key = os.getenv("GROQ_API_KEY")
        if not api_key:
            raise ValueError("GROQ_API_KEY not found in .env file")
        client = Groq(api_key=api_key)
        _model_cache[model_choice] = client
        logger.info("Groq Llama Vision model loaded and cached.")
        return _model_cache[model_choice]

    elif model_choice == 'ollama-llama-vision':
        logger.info("Ollama Llama Vision model ready to use.")
        return None

    else:
        logger.error(f"Invalid model choice: {model_choice}")
        raise ValueError("Invalid model choice.")
