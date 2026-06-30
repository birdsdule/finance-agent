# Runbook: Azure OpenAI Whisper for transcription

Goal: stand up an **Azure OpenAI** resource with a **Whisper** deployment, then put
its endpoint + key into `.env` so the pipeline can transcribe RhinoFinance audio.

You need: an Azure subscription with access to Azure OpenAI, and either the **Azure
Portal** or the **az CLI**. Pick one path below.

> **Region matters.** Whisper is only offered in some regions. Known-good at time of
> writing: **North Central US** and **West Europe**. If a deployment fails with
> "model not available", switch the resource region to one of these.

---

## Path A — Azure Portal (clicking)

1. **Create the resource**
   - Portal → search **"Azure OpenAI"** → **Create**.
   - Subscription / Resource group: pick or create one (e.g. `rg-distill-kol`).
   - Region: **North Central US** (or West Europe).
   - Name: e.g. `dkol-openai` (this becomes your endpoint host).
   - Pricing tier: **Standard S0** → Review + Create → Create.

2. **Deploy the Whisper model**
   - Open the resource → **Azure AI Foundry portal** (button "Go to Azure AI Foundry portal" / "Explore Azure AI Foundry").
   - Left nav → **Deployments** → **+ Deploy model** → **Deploy base model**.
   - Search **`whisper`** → select it → **Confirm**.
   - Deployment name: **`whisper`** (keep this exact — it's what `.env` expects).
   - Deployment type: **Standard** → **Deploy**.

3. **Grab endpoint + key**
   - Back on the resource → **Keys and Endpoint**.
   - Copy **Endpoint** (looks like `https://dkol-openai.openai.azure.com/`).
   - Copy **KEY 1**.

4. **Fill `.env`** (in the project root):
   ```
   AZURE_OPENAI_ENDPOINT=https://dkol-openai.openai.azure.com
   AZURE_OPENAI_API_KEY=<KEY 1>
   AZURE_WHISPER_DEPLOYMENT=whisper
   AZURE_OPENAI_API_VERSION=2024-06-01
   ```

---

## Path B — az CLI (scriptable)

```bash
# 0. Login + pick subscription
az login
az account set --subscription "<your-subscription-id-or-name>"

# 1. Variables
RG=rg-distill-kol
LOC=northcentralus
ACCT=dkol-openai            # must be globally unique-ish; becomes the endpoint host

# 2. Resource group + Azure OpenAI account
az group create --name $RG --location $LOC
az cognitiveservices account create \
  --name $ACCT --resource-group $RG \
  --kind OpenAI --sku S0 --location $LOC --yes

# 3. Deploy the Whisper model (deployment name = "whisper")
az cognitiveservices account deployment create \
  --name $ACCT --resource-group $RG \
  --deployment-name whisper \
  --model-name whisper --model-version "001" --model-format OpenAI \
  --sku-name Standard --sku-capacity 1

# 4. Read endpoint + key
az cognitiveservices account show \
  --name $ACCT --resource-group $RG \
  --query "properties.endpoint" -o tsv
az cognitiveservices account keys list \
  --name $ACCT --resource-group $RG \
  --query "key1" -o tsv
```

Put the two outputs into `.env` as `AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_KEY`
(deployment name `whisper`, api version `2024-06-01`).

---

## Verify it works

```bash
cd distillation-KOL
python -m pip install -e .               # openai SDK is a core dep
python - <<'PY'
from pathlib import Path
from distillation_kol import transcribe
# point at any small audio/mp3/m4a file you have:
print(transcribe.transcribe_azure(Path("sample.m4a"))[:200])
PY
```

A non-empty transcript means the resource is wired correctly. After that, the normal
pipeline (`dkol ingest` → `dkol distill`) will transcribe automatically.

---

## Cost & limits (so there are no surprises)

- **Whisper price**: ~$0.36 per audio-hour (≈ $0.006/min). ~$0.17 per 28-min video.
- **25 MB per request**: handled in code — we download the lowest-bitrate audio
  (`worstaudio`, ~51 kbps), which stays under 25 MB even for ~60-min videos. Oversized
  files are skipped with a warning rather than erroring.
- **Quota / rate limits**: the Whisper deployment has a requests-per-minute cap; the
  batch ingest paces requests, but if you see 429s, lower concurrency or raise the
  deployment capacity.
