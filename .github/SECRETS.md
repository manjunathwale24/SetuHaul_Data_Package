# GitHub Secrets & AWS Setup Required for SetuHaul Serverless Deploy

The workflow [deploy.yml](file:///Users/manjunath/setu/SetuHaul_Data_Package/.github/workflows/deploy.yml) uses **GitHub Actions OIDC** instead of long-lived IAM access keys.

## 1. GitHub Repository Secret

Add at **Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Description |
|---|---|
| `AWS_DEPLOY_ROLE_ARN` | IAM Role ARN trusted by `token.actions.githubusercontent.com` for your repo (`main` branch) with permissions to run `cdk deploy` |

## 2. One-Time AWS Prerequisites (`ap-southeast-2`)

1. **Bootstrap CDK** (one-time per account/region):
   ```bash
   cdk bootstrap aws://<ACCOUNT_ID>/ap-southeast-2
   ```
2. **Populate Secrets Manager (`setuhaul/app-secrets`)** created by the stack:
   * `GEMINI_API_KEY`: Google AI Studio key for `gemini-decision-1`
   * `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_HOST`: Langfuse Cloud credentials
   * `NVIDIA_API_KEY`: Optional local/fallback key
3. **Verify Amazon Ergo inference profile availability** in your deployment region:
   ```bash
   aws bedrock list-inference-profiles --region ap-southeast-2 | grep ergo
   ```
   *(If deploying Bedrock AgentCore Runtime separately, build `agentcore_runtime/Dockerfile.agentcore` for `linux/arm64` and configure VPC mode + authorizer.)*
