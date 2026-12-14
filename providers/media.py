import base64
import binascii
import json
import os
import re
import uuid
from urllib.parse import urlparse

from cryptography.fernet import InvalidToken

from models import MediaCredential, MediaJob, MediaUsageRecord, SharedUsageRecord, db
from .security import SafeSession, decrypt_credential, encrypt_credential


MODEL_DEFINITIONS = {
    "cloudflare": [
        {
            "type": "image",
            "model_id": "@cf/black-forest-labs/flux-1-schnell",
            "display_name": "FLUX.1 Schnell",
            "billing_env": "CLOUDFLARE_BILLING_STATUS",
            "default_billing": "unknown",
        },
    ],
    "gemini": [
        {
            "type": "image",
            "model_id": "gemini-2.5-flash-image",
            "display_name": "Gemini 2.5 Flash Image",
            "billing_env": "GEMINI_IMAGE_BILLING_STATUS",
            "default_billing": "paid",
        },
        {
            "type": "video",
            "model_id": "gemini-omni-1.2-flash",
            "display_name": "Gemini Omni 1.2 Flash",
            "billing_env": "GEMINI_VIDEO_BILLING_STATUS",
            "default_billing": "paid",
        },
    ],
    "bigmodel": [
        {
            "type": "video",
            "model_id": "cogvideox-flash",
            "display_name": "CogVideoX-Flash",
            "billing_env": "BIGMODEL_BILLING_STATUS",
            "default_billing": "free",
        },
    ],
}

SHARED_KEY_ENV = {
    "cloudflare": "CLOUDFLARE_API_TOKEN",
    "gemini": "GEMINI_API_KEY",
    "bigmodel": "BIGMODEL_API_KEY",
}

PROVIDER_LABELS = {
    "cloudflare": "Cloudflare Workers AI",
    "gemini": "Google Gemini",
    "bigmodel": "BigModel / Zhipu AI",
}


class MediaProviderError(RuntimeError):
    def __init__(self, message, rate_limited=False):
        super().__init__(message)
        self.rate_limited = rate_limited


class MediaService:
    def __init__(self, app):
        self.app = app

    def catalog(self, user_id):
        models = []
        for provider_id, definitions in MODEL_DEFINITIONS.items():
            if self._shared_configured(provider_id):
                for definition in definitions:
                    models.append(self._model_record(
                        definition,
                        provider_id,
                        "shared",
                        None,
                        self._billing_status(definition),
                    ))

        credentials = MediaCredential.query.filter_by(user_id=user_id).all()
        for credential in credentials:
            if credential.provider_id not in MODEL_DEFINITIONS:
                continue
            for definition in MODEL_DEFINITIONS[credential.provider_id]:
                models.append(self._model_record(
                    definition,
                    credential.provider_id,
                    "personal",
                    credential.id,
                    credential.billing_status,
                    credential.label,
                ))
        return models

    @staticmethod
    def _model_record(definition, provider_id, source, credential_id, billing_status, label=None):
        prefix = f"{source}:{provider_id}"
        if credential_id:
            prefix += f":{credential_id}"
        return {
            "id": f"{prefix}:{definition['type']}:{definition['model_id']}",
            "provider_id": provider_id,
            "provider_name": PROVIDER_LABELS[provider_id] + (f" — {label}" if label else ""),
            "type": definition["type"],
            "model_id": definition["model_id"],
            "display_name": definition["display_name"],
            "source": source,
            "billing_status": billing_status,
        }

    def _shared_configured(self, provider_id):
        if not os.getenv(SHARED_KEY_ENV[provider_id]):
            return False
        if provider_id == "cloudflare":
            account_id = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
            if not re.fullmatch(r"[a-fA-F0-9]{32}", account_id):
                return False
        return True

    @staticmethod
    def _billing_status(definition):
        configured = os.getenv(definition["billing_env"], definition["default_billing"]).lower()
        return configured if configured in {"free", "paid", "unknown"} else "unknown"

    def create_credential(self, user_id, data):
        provider_value = data.get("provider_id", "")
        label_value = data.get("label", "")
        key_value = data.get("api_key", "")
        billing_value = data.get("billing_status", "unknown")
        if not all(isinstance(value, str) for value in (provider_value, label_value, key_value, billing_value)):
            raise ValueError("Provider, label, key, and billing status must be text")
        provider_id = provider_value.strip().lower()
        label = label_value.strip()
        api_key = key_value.strip()
        billing_status = billing_value.lower()
        if provider_id not in MODEL_DEFINITIONS:
            raise ValueError("Unsupported media provider")
        if not label or len(label) > 100:
            raise ValueError("A label of 1-100 characters is required")
        if not api_key or len(api_key) > 4096:
            raise ValueError("A valid API key is required")
        if billing_status not in {"free", "paid", "unknown"}:
            raise ValueError("Invalid billing status")
        config = {}
        if provider_id == "cloudflare":
            account_value = data.get("account_id", "")
            if not isinstance(account_value, str):
                raise ValueError("Cloudflare account ID is required")
            account_id = account_value.strip()
            if not re.fullmatch(r"[a-fA-F0-9]{32}", account_id):
                raise ValueError("Cloudflare account ID is required")
            config["account_id"] = account_id

        credential = MediaCredential(
            id=str(uuid.uuid4()),
            user_id=user_id,
            provider_id=provider_id,
            label=label,
            encrypted_api_key=encrypt_credential(self.app, api_key),
            encrypted_config=encrypt_credential(self.app, json.dumps(config)) if config else None,
            billing_status=billing_status,
        )
        db.session.add(credential)
        db.session.commit()
        return credential

    @staticmethod
    def credentials_for_user(user_id):
        return MediaCredential.query.filter_by(user_id=user_id).order_by(MediaCredential.created_at.desc()).all()

    @staticmethod
    def delete_credential(user_id, credential_id):
        credential = MediaCredential.query.filter_by(user_id=user_id, id=credential_id).first()
        if not credential:
            return False
        MediaJob.query.filter_by(user_id=user_id, credential_id=credential_id).delete(synchronize_session=False)
        db.session.delete(credential)
        db.session.commit()
        return True

    def _find_model(self, user_id, model_id):
        for model in self.catalog(user_id):
            if model["id"] == model_id:
                return model
        raise ValueError("Media model not found or not available to this account")

    def _credentials_for_model(self, user_id, model):
        if model["source"] == "shared":
            if not self._shared_configured(model["provider_id"]):
                raise MediaProviderError("Shared media provider is not configured")
            key = os.getenv(SHARED_KEY_ENV[model["provider_id"]])
            config = {}
            if model["provider_id"] == "cloudflare":
                config["account_id"] = os.getenv("CLOUDFLARE_ACCOUNT_ID")
            return key, config, None
        credential = MediaCredential.query.filter_by(
            user_id=user_id,
            id=model["id"].split(":")[2],
            provider_id=model["provider_id"],
        ).first()
        if not credential:
            raise ValueError("Personal media credential not found")
        try:
            key = decrypt_credential(self.app, credential.encrypted_api_key)
            config = json.loads(decrypt_credential(self.app, credential.encrypted_config)) if credential.encrypted_config else {}
        except (InvalidToken, TypeError, ValueError) as exc:
            raise MediaProviderError("Saved media credential could not be decrypted") from exc
        return key, config, credential.id

    def _session(self, timeout=None):
        client = SafeSession(self.app)
        return client, timeout or (
            float(self.app.config.get("MEDIA_CONNECT_TIMEOUT", 5)),
            float(self.app.config.get("MEDIA_READ_TIMEOUT", 180)),
        )

    @staticmethod
    def _json_response(response, max_bytes):
        if response.status_code == 429:
            raise MediaProviderError("Provider rate limit reached", rate_limited=True)
        if response.status_code >= 400:
            raise MediaProviderError("Provider rejected the generation request")
        content_type = response.headers.get("Content-Type", "").lower()
        if not (content_type.startswith("application/json") or "+json" in content_type):
            raise MediaProviderError("The provider returned an unsupported content type")
        content_length = response.headers.get("Content-Length")
        try:
            if content_length and int(content_length) > max_bytes:
                raise MediaProviderError("The provider response exceeded the size limit")
        except ValueError as exc:
            raise MediaProviderError("The provider returned an invalid response size") from exc
        chunks = []
        size = 0
        for chunk in response.iter_content(chunk_size=65536):
            size += len(chunk)
            if size > max_bytes:
                raise MediaProviderError("The provider response exceeded the size limit")
            chunks.append(chunk)
        try:
            result = json.loads(b"".join(chunks))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise MediaProviderError("The provider returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise MediaProviderError("The provider returned an unsupported response")
        return result

    @staticmethod
    def _media_result(media_type, mime_type, data):
        allowed_types = {
            "image": {"image/jpeg", "image/png", "image/webp"},
            "video": {"video/mp4", "video/webm"},
        }
        if (
            media_type not in allowed_types
            or mime_type not in allowed_types[media_type]
            or not isinstance(data, str)
        ):
            raise MediaProviderError("The provider returned unsupported media")
        try:
            base64.b64decode(data, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise MediaProviderError("The provider returned invalid media data") from exc
        return {
            "status": "completed",
            "media_type": media_type,
            "mime_type": mime_type,
            "data": data,
        }

    def _generate_cloudflare_image(self, key, config, prompt):
        account_id = config.get("account_id")
        if not re.fullmatch(r"[a-fA-F0-9]{32}", account_id or ""):
            raise MediaProviderError("Cloudflare account ID is missing")
        model_id = MODEL_DEFINITIONS["cloudflare"][0]["model_id"]
        url = (
            "https://api.cloudflare.com/client/v4/accounts/"
            f"{account_id}/ai/run/{model_id}"
        )
        client, timeout = self._session()
        response = client.post(
            url,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"prompt": prompt},
            timeout=timeout,
            stream=True,
        )
        data = self._json_response(response, int(self.app.config.get("MEDIA_MAX_RESPONSE_BYTES", 25000000)))
        result = data.get("result")
        image = result.get("image") if isinstance(result, dict) else None
        if not image:
            raise MediaProviderError("The image provider returned no image")
        return self._media_result("image", "image/jpeg", image)

    def _generate_gemini_image(self, key, prompt):
        model_id = "gemini-2.5-flash-image"
        url = "https://generativelanguage.googleapis.com/v1beta/interactions"
        client, timeout = self._session()
        response = client.post(
            url,
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json={"model": model_id, "input": prompt, "store": False},
            timeout=timeout,
            stream=True,
        )
        data = self._json_response(response, int(self.app.config.get("MEDIA_MAX_RESPONSE_BYTES", 25000000)))
        for step in data.get("steps", []):
            if not isinstance(step, dict):
                continue
            if step.get("type") != "model_output":
                continue
            for part in step.get("content", []):
                if isinstance(part, dict) and part.get("type") == "image" and part.get("data"):
                    return self._media_result("image", part.get("mime_type") or "image/png", part["data"])
        raise MediaProviderError("The image provider returned no image")

    def _generate_gemini_video(self, key, prompt):
        client, timeout = self._session()
        response = client.post(
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json={
                "model": "gemini-omni-1.2-flash",
                "input": prompt,
                "store": False,
            },
            timeout=timeout,
            stream=True,
        )
        data = self._json_response(response, int(self.app.config.get("MEDIA_MAX_RESPONSE_BYTES", 25000000)))
        for step in data.get("steps", []):
            if not isinstance(step, dict):
                continue
            if step.get("type") != "model_output":
                continue
            for part in step.get("content", []):
                if isinstance(part, dict) and part.get("type") == "video" and part.get("data"):
                    return self._media_result("video", part.get("mime_type") or "video/mp4", part["data"])
        raise MediaProviderError("The video provider returned no video")

    def _start_bigmodel_video(self, key, prompt, user_id, model):
        client, timeout = self._session()
        response = client.post(
            "https://open.bigmodel.cn/api/paas/v4/videos/generations",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"model": "cogvideox-flash", "prompt": prompt, "quality": "speed"},
            timeout=timeout,
            stream=True,
        )
        data = self._json_response(response, int(self.app.config.get("MEDIA_MAX_RESPONSE_BYTES", 25000000)))
        remote_id = data.get("id")
        if not isinstance(remote_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", remote_id):
            raise MediaProviderError("The video provider returned no task ID")
        job = MediaJob(
            user_id=user_id,
            credential_id=model.get("credential_id"),
            provider_id="bigmodel",
            model_id="cogvideox-flash",
            source=model["source"],
            remote_task_id=remote_id,
            status="pending",
        )
        db.session.add(job)
        self._record_usage(user_id, model, commit=False)
        db.session.commit()
        return {"status": "pending", "job_id": job.id}

    def generate(self, user_id, model_id, prompt):
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt is required")
        model = self._find_model(user_id, model_id)
        prompt_limit = 512 if model["provider_id"] == "bigmodel" else 2000
        if len(prompt) > prompt_limit:
            raise ValueError(f"Prompt must contain no more than {prompt_limit} characters")
        key, config, credential_id = self._credentials_for_model(user_id, model)
        model["credential_id"] = credential_id
        if model["type"] == "image" and model["provider_id"] == "cloudflare":
            result = self._generate_cloudflare_image(key, config, prompt.strip())
        elif model["type"] == "image" and model["provider_id"] == "gemini":
            result = self._generate_gemini_image(key, prompt.strip())
        elif model["type"] == "video" and model["provider_id"] == "gemini":
            result = self._generate_gemini_video(key, prompt.strip())
        elif model["type"] == "video" and model["provider_id"] == "bigmodel":
            return self._start_bigmodel_video(key, prompt.strip(), user_id, model)
        else:
            raise ValueError("Unsupported media model")
        self._record_usage(user_id, model)
        return result

    def _record_usage(self, user_id, model, commit=True):
        if model["source"] == "shared":
            db.session.add(SharedUsageRecord(
                user_id=user_id,
                provider_id=model["provider_id"],
                model_id=model["model_id"],
                requests=1,
            ))
        else:
            db.session.add(MediaUsageRecord(
                user_id=user_id,
                provider_id=model["provider_id"],
                model_id=model["model_id"],
                requests=1,
            ))
        if commit:
            db.session.commit()

    def record_job_error(self, job, rate_limited=False):
            self.record_error(job.user_id, {
                "source": job.source,
                "provider_id": job.provider_id,
                "model_id": job.model_id,
            }, rate_limited=rate_limited)

    def record_error(self, user_id, model, rate_limited=False):
        if model["source"] == "shared":
            db.session.add(SharedUsageRecord(
                user_id=user_id,
                provider_id=model["provider_id"],
                model_id=model["model_id"],
                requests=0,
                error=True,
                rate_limited=rate_limited,
            ))
        else:
            db.session.add(MediaUsageRecord(
                user_id=user_id,
                provider_id=model["provider_id"],
                model_id=model["model_id"],
                requests=0,
                errors=1,
                rate_limits=1 if rate_limited else 0,
            ))
        db.session.commit()

    def get_job(self, user_id, job_id):
        return MediaJob.query.filter_by(user_id=user_id, id=job_id).first()

    def poll_job(self, job):
        if job.status != "pending":
            return self._job_response(job)
        if job.source == "shared":
            key = os.getenv(SHARED_KEY_ENV[job.provider_id])
        else:
            credential = MediaCredential.query.filter_by(
                user_id=job.user_id,
                id=job.credential_id,
            ).first()
            if not credential:
                raise MediaProviderError("Personal media credential was deleted")
            try:
                key = decrypt_credential(self.app, credential.encrypted_api_key)
            except (InvalidToken, TypeError, ValueError) as exc:
                raise MediaProviderError("Saved media credential could not be decrypted") from exc
        if not key:
            raise MediaProviderError("Media provider is not configured")

        client, timeout = self._session()
        response = client.get(
            f"https://open.bigmodel.cn/api/paas/v4/async-result/{job.remote_task_id}",
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout,
            stream=True,
        )
        data = self._json_response(response, int(self.app.config.get("MEDIA_MAX_RESPONSE_BYTES", 25000000)))
        status_value = data.get("task_status")
        status = status_value.upper() if isinstance(status_value, str) else ""
        if status == "SUCCESS":
            result = data.get("video_result") or []
            url = result[0].get("url") if isinstance(result, list) and result and isinstance(result[0], dict) else None
            try:
                parsed_url = urlparse(url) if isinstance(url, str) else None
                hostname = parsed_url.hostname if parsed_url else None
                port = parsed_url.port if parsed_url else None
            except ValueError:
                parsed_url = None
                hostname = None
                port = None
            if (
                not parsed_url
                or parsed_url.scheme != "https"
                or parsed_url.username
                or parsed_url.password
                or port not in (None, 443)
                or not hostname
                or not (hostname == "bigmodel.cn" or hostname.endswith(".bigmodel.cn"))
            ):
                job.status = "failed"
                job.error = "The provider returned an unsupported media URL"
                self.record_job_error(job)
            else:
                job.status = "completed"
                job.result_url = url
        elif status == "FAIL":
            job.status = "failed"
            job.error = "The video generation failed at the provider"
            self.record_job_error(job)
        else:
            job.status = "pending"
        db.session.commit()
        return self._job_response(job)

    @staticmethod
    def _job_response(job):
        return {
            "status": job.status,
            "job_id": job.id,
            "media_type": "video",
            "url": job.result_url,
            "error": job.error,
        }
