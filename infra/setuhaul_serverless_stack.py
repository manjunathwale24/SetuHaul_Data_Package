"""AWS CDK stack: S3 + CloudFront + WAF -> API Gateway HTTP API -> Lambda -> Aurora Serverless v2 + Bedrock Ergo."""

from __future__ import annotations

from pathlib import Path
from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_apigatewayv2 as apigwv2,
    aws_apigatewayv2_integrations as apigw_integrations,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_cloudwatch as cloudwatch,
    aws_ec2 as ec2,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_rds as rds,
    aws_s3 as s3,
    aws_s3_deployment as s3deploy,
    aws_secretsmanager as secretsmanager,
)
from constructs import Construct

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
UI_DIST_PATH = PACKAGE_ROOT / "setu-ui" / "dist" / "setu-ui" / "browser"
LAMBDA_LAYER_PATH = PACKAGE_ROOT / "infra" / "lambda_layer"


class SetuHaulServerlessStack(Stack):
    """Single-origin serverless stack for SetuHaul."""

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # 1. VPC (isolated subnets for Aurora Serverless v2 — Data API avoids NAT cost for Lambda)
        vpc = ec2.Vpc(
            self,
            "SetuHaulVpc",
            max_azs=2,
            nat_gateways=0,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="Isolated",
                    subnet_type=ec2.SubnetType.PRIVATE_ISOLATED,
                    cidr_mask=24,
                )
            ],
        )

        # 2. Aurora Serverless v2 (PostgreSQL) with auto-pause (min_capacity=0)
        db_cluster = rds.DatabaseCluster(
            self,
            "SetuHaulAurora",
            engine=rds.DatabaseClusterEngine.aurora_postgres(
                version=rds.AuroraPostgresEngineVersion.VER_16_4
            ),
            writer=rds.ClusterInstance.serverless_v2("Writer"),
            serverless_v2_min_capacity=0,
            serverless_v2_max_capacity=4,
            default_database_name="setuhaul",
            enable_data_api=True,
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            storage_encrypted=True,
            backup=rds.BackupProps(retention=Duration.days(7)),
            removal_policy=RemovalPolicy.SNAPSHOT,
        )

        # 3. Secrets Manager for Gemini Decision 1, Langfuse Cloud, and optional NVIDIA fallback
        app_secrets = secretsmanager.Secret(
            self,
            "SetuHaulAppSecrets",
            secret_name="setuhaul/app-secrets",
            description="Runtime keys for Gemini Decision 1, Langfuse Cloud, and optional NVIDIA NIM fallback.",
            generate_secret_string=secretsmanager.SecretStringGenerator(
                secret_string_template='{"GEMINI_API_KEY":"","LANGFUSE_PUBLIC_KEY":"","LANGFUSE_SECRET_KEY":"","LANGFUSE_HOST":"https://cloud.langfuse.com","NVIDIA_API_KEY":""}',
                generate_key="_placeholder",
            ),
        )

        # 4. API Lambda (handles HTTP API v2 /api/* + AgentCore Gateway deterministic tools)
        api_log_group = logs.LogGroup(
            self,
            "SetuHaulApiLogs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

        layers: list[lambda_.ILayerVersion] = []
        if LAMBDA_LAYER_PATH.exists():
            layers.append(
                lambda_.LayerVersion(
                    self,
                    "SetuHaulDepsLayer",
                    code=lambda_.Code.from_asset(str(LAMBDA_LAYER_PATH)),
                    compatible_runtimes=[lambda_.Runtime.PYTHON_3_12],
                    compatible_architectures=[lambda_.Architecture.ARM_64],
                    description="ARM64 Python 3.12 runtime dependencies for SetuHaul API Lambda",
                )
            )

        api_fn = lambda_.Function(
            self,
            "SetuHaulApiFn",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="api.aws_lambda_handler.lambda_handler",
            layers=layers,
            code=lambda_.Code.from_asset(
                str(PACKAGE_ROOT),
                exclude=[
                    ".git",
                    ".github",
                    ".agents",
                    ".venv",
                    "setu-ui",
                    "infra",
                    "tests",
                    "eval_results",
                    "cdk-outputs.json",
                    "*.db",
                    ".env*",
                    "__pycache__",
                ],
            ),
            memory_size=512,
            timeout=Duration.seconds(30),
            log_group=api_log_group,
            environment={
                "APP_SECRETS_ARN": app_secrets.secret_arn,
                "DB_SECRET_ARN": db_cluster.secret.secret_arn if db_cluster.secret else "",
                "DB_CLUSTER_ARN": db_cluster.cluster_arn,
                "DB_NAME": "setuhaul",
                "USE_BEDROCK": "true",
                "BEDROCK_MODEL_ID": "global.amazon.ergo-1.0",
                "SETUHAUL_STRUCTURED_LOGS": "true",
                "CW_METRIC_NAMESPACE": "SetuHaul/Operations",
            },
        )

        app_secrets.grant_read(api_fn)
        db_cluster.grant_data_api_access(api_fn)
        if db_cluster.secret:
            db_cluster.secret.grant_read(api_fn)

        # Least-privilege Bedrock IAM for Amazon Ergo cross-region inference profile + foundation model
        api_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
                resources=[
                    f"arn:aws:bedrock:*:{self.account}:inference-profile/global.amazon.ergo-1.0",
                    f"arn:aws:bedrock:*:{self.account}:inference-profile/us.amazon.ergo-1.0",
                    "arn:aws:bedrock:*::foundation-model/amazon.ergo-1.0",
                ],
            )
        )

        # 5. API Gateway HTTP API v2
        http_api = apigwv2.HttpApi(
            self,
            "SetuHaulHttpApi",
            api_name="setuhaul-http-api",
        )
        http_api.add_routes(
            path="/api/{proxy+}",
            methods=[apigwv2.HttpMethod.ANY],
            integration=apigw_integrations.HttpLambdaIntegration("ApiIntegration", api_fn),
        )

        # 6. Private S3 Bucket + CloudFront Single-Origin Distribution (OAC)
        ui_bucket = s3.Bucket(
            self,
            "SetuHaulUiBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        api_domain = f"{http_api.api_id}.execute-api.{self.region}.amazonaws.com"
        distribution = cloudfront.Distribution(
            self,
            "SetuHaulCdn",
            default_root_object="index.html",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(ui_bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
            ),
            additional_behaviors={
                "/api/*": cloudfront.BehaviorOptions(
                    origin=origins.HttpOrigin(api_domain),
                    allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                    origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                )
            },
            error_responses=[
                cloudfront.ErrorResponse(
                    http_status=403,
                    response_http_status=200,
                    response_page_path="/index.html",
                    ttl=Duration.seconds(0),
                ),
                cloudfront.ErrorResponse(
                    http_status=404,
                    response_http_status=200,
                    response_page_path="/index.html",
                    ttl=Duration.seconds(0),
                ),
            ],
        )

        if UI_DIST_PATH.exists():
            s3deploy.BucketDeployment(
                self,
                "DeploySetuUi",
                sources=[s3deploy.Source.asset(str(UI_DIST_PATH))],
                destination_bucket=ui_bucket,
                distribution=distribution,
                distribution_paths=["/*"],
            )

        # 7. CloudWatch Alarms
        cloudwatch.Alarm(
            self,
            "SetuHaulApiErrorsAlarm",
            metric=api_fn.metric_errors(period=Duration.minutes(5)),
            threshold=5,
            evaluation_periods=1,
            alarm_description="SetuHaul Lambda unhandled errors exceeded 5 in 5 minutes",
        )
        cloudwatch.Alarm(
            self,
            "SetuHaulIntegrityAlarm",
            metric=cloudwatch.Metric(
                namespace="SetuHaul/Operations",
                metric_name="IntegrityConflicts",
                statistic="Maximum",
                period=Duration.minutes(5),
            ),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            alarm_description="SlotEngine integrity check detected active overlap or conflict",
        )
        cloudwatch.Alarm(
            self,
            "SetuHaulDecisionLatencyAlarm",
            metric=cloudwatch.Metric(
                namespace="SetuHaul/Operations",
                metric_name="DecisionLatencyMs",
                statistic="p99",
                period=Duration.minutes(5),
            ),
            threshold=2500,
            evaluation_periods=2,
            alarm_description="Gemini Decision 1 p99 latency exceeded 2500 ms",
        )

        # Outputs
        CfnOutput(self, "CloudFrontUrl", value=f"https://{distribution.distribution_domain_name}")
        CfnOutput(self, "HttpApiEndpoint", value=http_api.api_endpoint)
        CfnOutput(self, "UiBucketName", value=ui_bucket.bucket_name)
        CfnOutput(self, "AuroraClusterArn", value=db_cluster.cluster_arn)
        CfnOutput(self, "AppSecretsArn", value=app_secrets.secret_arn)
        CfnOutput(self, "ApiLambdaArn", value=api_fn.function_arn)
