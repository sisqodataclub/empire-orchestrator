# llm.py
import os
import time
import logging
from openai import OpenAI

logger = logging.getLogger(__name__)

class NativeLLM:
    def __init__(self, api_key, base_url="https://api.deepseek.com", model="deepseek-chat", temperature=0.7):
        self.client = OpenAI(api_key=api_key, base_url=base_url)
        self.model = model
        self.temperature = temperature

    def call(self, messages):
        last_err = None
        for attempt, timeout_secs in enumerate([90, 120, 150], 1):
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=self.temperature,
                    timeout=timeout_secs,
                )
                try:
                    usage = getattr(response, 'usage', None)
                    if usage is not None:
                        pt = getattr(usage, 'prompt_tokens', None)
                        hit = getattr(usage, 'prompt_cache_hit_tokens', None)
                        miss = getattr(usage, 'prompt_cache_miss_tokens', None)
                        if hit is None or miss is None:
                            details = getattr(usage, 'prompt_tokens_details', None)
                            if details is not None:
                                if hit is None:
                                    hit = getattr(details, 'cached_tokens', None)
                                if miss is None and pt is not None and hit is not None:
                                    miss = pt - hit
                        logger.info(
                            'llm cache: model=%s prompt_tokens=%s cache_hit_tokens=%s cache_miss_tokens=%s',
                            self.model, pt, hit, miss,
                        )
                except Exception:
                    pass
                return response.choices[0].message.content
            except Exception as e:
                last_err = e
                err_str = str(e).lower()
                if any(kw in err_str for kw in ('401', '403', 'unauthorized', 'quota', 'billing')):
                    raise
                if attempt < 3:
                    time.sleep(5 * attempt)
        raise RuntimeError(f"LLM call failed after 3 attempts: {last_err}")
