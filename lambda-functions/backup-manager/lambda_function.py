"""
ArchLens Backup Manager Lambda
Takes backups/snapshots of affected resources before changes are applied.
Handles rollback by restoring from backups if deployment fails.
"""

import json
import boto3
import os
import re
import logging
from datetime import datetime
from botocore.config import Config
from botocore.exceptions import ClientError

# Configure logging
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Initialize clients
sts_client = boto3.client('sts')
s3_client = boto3.client('s3')
dynamodb = boto3.resource('dynamodb')

# Configuration from environment variables
DATA_BUCKET = os.environ.get('DATA_BUCKET', 'archlens-data')
BACKUPS_BUCKET = os.environ.get('BACKUPS_BUCKET', 'archlens-backups')
AUDIT_TABLE = os.environ.get('AUDIT_TABLE', 'archlens-audit')
BACKUP_VAULT = os.environ.get('BACKUP_VAULT', 'archlens-pre-change-rule')
SNS_TOPIC_ARN = os.environ.get('SNS_TOPIC_ARN', '')
MODEL_ID = os.environ.get('BEDROCK_MODEL_ID') or os.environ.get('MODEL_ID', 'apac.anthropic.claude-3-5-sonnet-20241022-v2:0')
BEDROCK_REGION = os.environ.get('BEDROCK_REGION', 'ap-south-1')
BEDROCK_READ_TIMEOUT = int(os.environ.get('BEDROCK_READ_TIMEOUT', 60))

bedrock_runtime = boto3.client(
    'bedrock-runtime',
    region_name=BEDROCK_REGION,
    config=Config(read_timeout=BEDROCK_READ_TIMEOUT, retries={'max_attempts': 2}),
)

# Map ArchLens resource types to Cloud Control TypeNames for complete config capture
CLOUD_CONTROL_TYPES = {
    'S3': 'AWS::S3::Bucket',
    'EC2': 'AWS::EC2::Instance',
    'RDS': 'AWS::RDS::DBInstance',
    'Aurora': 'AWS::RDS::DBCluster',
    'DynamoDB': 'AWS::DynamoDB::Table',
    'EBS': 'AWS::EC2::Volume',
    'VPC': 'AWS::EC2::VPC',
    'Subnet': 'AWS::EC2::Subnet',
    'SecurityGroup': 'AWS::EC2::SecurityGroup',
    'Lambda': 'AWS::Lambda::Function',
    'IAMRole': 'AWS::IAM::Role',
    'KMS': 'AWS::KMS::Key',
    'SQS': 'AWS::SQS::Queue',
    'SNS': 'AWS::SNS::Topic',
    'CloudWatchLogs': 'AWS::Logs::LogGroup',
    'ELB': 'AWS::ElasticLoadBalancingV2::LoadBalancer',
}

# Destructive prefixes strictly blocked during forward remediation (Zero-Deletion Policy)
FORBIDDEN_OP_PREFIXES = (
    'delete_', 'terminate_', 'destroy_', 'drop_', 'remove_', 'purge_', 'deregister_', 'revoke_'
)


def assume_client_role(role_arn, external_id=None):
    """Assume client role with WRITE permissions for backup operations."""
    assume_params = {
        'RoleArn': role_arn,
        'RoleSessionName': f'ArchLens-Backup-{datetime.utcnow().strftime("%Y%m%d%H%M%S")}',
        'DurationSeconds': 3600
    }
    if external_id:
        assume_params['ExternalId'] = external_id

    try:
        response = sts_client.assume_role(**assume_params)
        credentials = response['Credentials']
        return {
            'aws_access_key_id': credentials['AccessKeyId'],
            'aws_secret_access_key': credentials['SecretAccessKey'],
            'aws_session_token': credentials['SessionToken']
        }
    except ClientError as e:
        logger.error(f"Failed to assume role: {e.response['Error']['Message']}")
        raise


def get_client(service, credentials, region):
    """Create boto3 client with assumed credentials."""
    return boto3.client(
        service,
        aws_access_key_id=credentials['aws_access_key_id'],
        aws_secret_access_key=credentials['aws_secret_access_key'],
        aws_session_token=credentials['aws_session_token'],
        region_name=region
    )


def backup_ec2_instance(credentials, region, instance_id, scan_id):
    """Create AMI backup of an EC2 instance."""
    ec2 = get_client('ec2', credentials, region)
    backup_result = {
        'resource_type': 'EC2',
        'resource_id': instance_id,
        'region': region,
        'backup_type': 'AMI',
        'status': 'pending'
    }

    try:
        timestamp = datetime.utcnow().strftime('%Y%m%d%H%M%S')
        response = ec2.create_image(
            InstanceId=instance_id,
            Name=f"archlens-backup-{instance_id}-{timestamp}",
            Description=f"ArchLens pre-change backup for scan {scan_id}",
            NoReboot=True,
            TagSpecifications=[{
                'ResourceType': 'image',
                'Tags': [
                    {'Key': 'CreatedBy', 'Value': 'ArchLens'},
                    {'Key': 'ScanId', 'Value': scan_id},
                    {'Key': 'SourceInstance', 'Value': instance_id},
                    {'Key': 'Purpose', 'Value': 'PreChangeBackup'},
                    {'Key': 'CreatedAt', 'Value': datetime.utcnow().isoformat()}
                ]
            }]
        )
        backup_result['backup_id'] = response['ImageId']
        backup_result['status'] = 'completed'
        backup_result['restore_info'] = f"Use AMI {response['ImageId']} to launch replacement instance"
        logger.info(f"Created AMI {response['ImageId']} for EC2 {instance_id}")
    except ClientError as e:
        backup_result['status'] = 'failed'
        backup_result['error'] = e.response['Error']['Message']
        logger.error(f"Failed to backup EC2 {instance_id}: {e.response['Error']['Message']}")

    return backup_result


def backup_rds_instance(credentials, region, db_identifier, scan_id):
    """Create snapshot of an RDS instance."""
    rds = get_client('rds', credentials, region)
    backup_result = {
        'resource_type': 'RDS',
        'resource_id': db_identifier,
        'region': region,
        'backup_type': 'Snapshot',
        'status': 'pending'
    }

    try:
        timestamp = datetime.utcnow().strftime('%Y%m%d%H%M%S')
        snapshot_id = f"archlens-{db_identifier}-{timestamp}"

        response = rds.create_db_snapshot(
            DBSnapshotIdentifier=snapshot_id,
            DBInstanceIdentifier=db_identifier,
            Tags=[
                {'Key': 'CreatedBy', 'Value': 'ArchLens'},
                {'Key': 'ScanId', 'Value': scan_id},
                {'Key': 'Purpose', 'Value': 'PreChangeBackup'},
                {'Key': 'CreatedAt', 'Value': datetime.utcnow().isoformat()}
            ]
        )
        backup_result['backup_id'] = snapshot_id
        backup_result['status'] = 'completed'
        backup_result['restore_info'] = f"Restore from snapshot {snapshot_id}"
        logger.info(f"Created RDS snapshot {snapshot_id}")
    except ClientError as e:
        backup_result['status'] = 'failed'
        backup_result['error'] = e.response['Error']['Message']
        logger.error(f"Failed to backup RDS {db_identifier}: {e.response['Error']['Message']}")

    return backup_result


def backup_dynamodb_table(credentials, region, table_name, scan_id):
    """Create on-demand backup of a DynamoDB table."""
    ddb = get_client('dynamodb', credentials, region)
    clean_table_name = table_name.split('/')[-1] if '/' in table_name else table_name
    clean_table_name = clean_table_name.replace('arn:aws:dynamodb:', '').replace('table:', '').strip()
    backup_result = {
        'resource_type': 'DynamoDB',
        'resource_id': clean_table_name,
        'region': region,
        'backup_type': 'OnDemandBackup',
        'status': 'pending'
    }

    try:
        import re
        timestamp = datetime.utcnow().strftime('%Y%m%d%H%M%S')
        raw_name = f"archlens-{clean_table_name}-{timestamp}"
        backup_name = re.sub(r'[^a-zA-Z0-9_.-]', '-', raw_name)[:255]

        response = ddb.create_backup(
            TableName=clean_table_name,
            BackupName=backup_name
        )
        backup_arn = response.get('BackupDetails', {}).get('BackupArn', '')
        backup_result['backup_id'] = backup_arn
        backup_result['backup_name'] = backup_name
        backup_result['status'] = 'completed'
        backup_result['restore_info'] = f"Restore from backup {backup_name} (ARN: {backup_arn})"
        logger.info(f"Created DynamoDB backup {backup_name}")
    except ClientError as e:
        backup_result['status'] = 'failed'
        backup_result['error'] = e.response['Error']['Message']
        logger.error(f"Failed to backup DynamoDB {clean_table_name}: {e.response['Error']['Message']}")

    return backup_result


def backup_ebs_volume(credentials, region, volume_id, scan_id):
    """Create snapshot of an EBS volume."""
    ec2 = get_client('ec2', credentials, region)
    backup_result = {
        'resource_type': 'EBS',
        'resource_id': volume_id,
        'region': region,
        'backup_type': 'Snapshot',
        'status': 'pending'
    }

    try:
        response = ec2.create_snapshot(
            VolumeId=volume_id,
            Description=f"ArchLens pre-change backup - scan {scan_id}",
            TagSpecifications=[{
                'ResourceType': 'snapshot',
                'Tags': [
                    {'Key': 'CreatedBy', 'Value': 'ArchLens'},
                    {'Key': 'ScanId', 'Value': scan_id},
                    {'Key': 'SourceVolume', 'Value': volume_id},
                    {'Key': 'Purpose', 'Value': 'PreChangeBackup'},
                    {'Key': 'CreatedAt', 'Value': datetime.utcnow().isoformat()}
                ]
            }]
        )
        backup_result['backup_id'] = response['SnapshotId']
        backup_result['status'] = 'completed'
        backup_result['restore_info'] = f"Create volume from snapshot {response['SnapshotId']}"
        logger.info(f"Created EBS snapshot {response['SnapshotId']} for volume {volume_id}")
    except ClientError as e:
        backup_result['status'] = 'failed'
        backup_result['error'] = e.response['Error']['Message']
        logger.error(f"Failed to backup EBS {volume_id}: {e.response['Error']['Message']}")

    return backup_result


def _extract_account_id(role_arn, architecture_data=None):
    """Extract 12-digit AWS Account ID from role ARN or architecture data."""
    if role_arn and ':' in str(role_arn):
        parts = str(role_arn).split(':')
        if len(parts) >= 5 and parts[4].isdigit():
            return parts[4]
    if isinstance(architecture_data, dict):
        acc = architecture_data.get('accountId') or architecture_data.get('account_id')
        if acc:
            return str(acc)
    return 'unknown'


def _clean_resource_identifier(resource_type, resource_id):
    """Normalize resource identifier for Cloud Control get_resource."""
    rid = str(resource_id or '').strip()
    if resource_type == 'S3':
        return rid.replace('arn:aws:s3:::', '').split('/')[0].strip()
    if resource_type == 'DynamoDB' and '/' in rid:
        return rid.split('/')[-1]
    if resource_type == 'IAMRole' and '/' in rid:
        return rid.split('/')[-1]
    if resource_type == 'Lambda' and ':function:' in rid:
        return rid.split(':function:')[-1].split(':')[0]
    return rid


def _capture_live_resource_config(credentials, resource, default_region):
    """
    Capture the COMPLETE live configuration of ANY AWS resource directly from the client account.
    Uses AWS Cloud Control API (get_resource) as primary universal capture, plus raw service
    describe/get calls for sub-resources (e.g. S3 PublicAccessBlock/Versioning/Encryption/Logging),
    without modifying or dropping any field.
    """
    resource_type = resource.get('type', '')
    resource_id = resource.get('id', '')
    res_region = resource.get('region') or default_region
    cfn_type = resource.get('cfn_type') or CLOUD_CONTROL_TYPES.get(resource_type)
    clean_id = _clean_resource_identifier(resource_type, resource_id)

    live_snapshot = {
        'resource_type': resource_type,
        'resource_id': resource_id,
        'clean_id': clean_id,
        'region': res_region,
        'cfn_type': cfn_type,
        'cloud_control_properties': None,
        'service_details': {},
        'discovered_record': resource,
        'captured_at': datetime.utcnow().isoformat(),
    }

    if not credentials or not clean_id:
        return live_snapshot

    # 1. Universal Cloud Control API get_resource (complete raw JSON properties)
    if cfn_type:
        try:
            cc = get_client('cloudcontrol', credentials, res_region)
            cc_resp = cc.get_resource(TypeName=cfn_type, Identifier=clean_id)
            props_raw = cc_resp.get('ResourceDescription', {}).get('Properties')
            live_snapshot['cloud_control_properties'] = (
                json.loads(props_raw) if isinstance(props_raw, str) else props_raw
            )
        except Exception as cc_err:
            live_snapshot['cloud_control_note'] = str(cc_err)

    # 2. Supplementary raw S3 sub-resource configs (PublicAccessBlock, Versioning, Encryption, Logging)
    if resource_type == 'S3':
        s3 = get_client('s3', credentials, res_region)
        for key, fn, arg in [
            ('PublicAccessBlock', lambda: s3.get_public_access_block(Bucket=clean_id).get('PublicAccessBlockConfiguration'), None),
            ('Versioning', lambda: s3.get_bucket_versioning(Bucket=clean_id), None),
            ('Encryption', lambda: s3.get_bucket_encryption(Bucket=clean_id).get('ServerSideEncryptionConfiguration'), None),
            ('Logging', lambda: s3.get_bucket_logging(Bucket=clean_id).get('LoggingEnabled'), None),
        ]:
            try:
                live_snapshot['service_details'][key] = fn()
            except ClientError as se:
                live_snapshot['service_details'][key] = {'_not_configured': se.response['Error']['Code']}
            except Exception as se:
                live_snapshot['service_details'][key] = {'_error': str(se)}
    elif resource_type == 'EC2' and clean_id.startswith('i-'):
        try:
            ec2 = get_client('ec2', credentials, res_region)
            attr = ec2.describe_instance_attribute(InstanceId=clean_id, Attribute='disableApiTermination')
            live_snapshot['service_details']['DisableApiTermination'] = attr.get('DisableApiTermination', {})
        except Exception as ee:
            live_snapshot['service_details']['DisableApiTermination_error'] = str(ee)

    return live_snapshot


def export_resource_configuration(credentials, region, resources, scan_id, account_id='unknown'):
    """
    Export complete live resource configurations as an immutable JSON backup in S3,
    uniquely scoped by accountId + scanId + timestamp.
    """
    configs = []
    timestamp = datetime.utcnow().strftime('%Y%m%d%H%M%S')

    for resource in resources:
        configs.append(_capture_live_resource_config(credentials, resource, region))

    config_key = f"configurations/{account_id}/{scan_id}-{timestamp}/resource-configs.json"
    s3_client.put_object(
        Bucket=BACKUPS_BUCKET,
        Key=config_key,
        Body=json.dumps(configs, default=str, indent=2),
        ContentType='application/json',
        Metadata={
            'account-id': str(account_id),
            'scan-id': str(scan_id),
            'resource-count': str(len(configs)),
            'exported-at': datetime.utcnow().isoformat()
        }
    )

    return {
        'config_backup_key': config_key,
        'resources_exported': len(configs),
        'bucket': BACKUPS_BUCKET,
        'configs': configs,
    }


def identify_resources_to_backup(recommendations, architecture_data):
    """
    Analyze recommendations to determine which resources need backup.
    Returns a list of resources that will be affected by the changes.
    """
    affected_resources = []
    seen_ids = set()
    all_res = architecture_data.get('resources', [])

    # Collect target resource IDs mentioned in recommendations
    target_ids = set()
    for rec in recommendations:
        for resource_id in rec.get('affected_resources', []):
            if resource_id:
                clean_id = str(resource_id).strip()
                target_ids.add(clean_id.lower())
                target_ids.add(clean_id.lower().replace('arn:aws:s3:::', ''))
                target_ids.add(clean_id.lower().split('/')[-1])

    # Match against architecture resources
    for resource in all_res:
        rid = str(resource.get('id', '')).lower().strip()
        rname = str(resource.get('name', '')).lower().strip()
        rarn = str(resource.get('arn', '')).lower().strip()
        clean_rid = rid.replace('arn:aws:s3:::', '').split('/')[-1]

        if (rid in target_ids or rname in target_ids or rarn in target_ids or clean_rid in target_ids or
            any(t == rid or t == rname or t == clean_rid for t in target_ids)):
            if resource.get('id') not in seen_ids:
                seen_ids.add(resource.get('id'))
                affected_resources.append(resource)

    # If any target_ids weren't matched in architecture_data, include them directly as target items
    for rec in recommendations:
        for resource_id in rec.get('affected_resources', []):
            clean_name = str(resource_id).replace('arn:aws:s3:::', '').strip()
            if clean_name not in seen_ids and resource_id not in seen_ids:
                seen_ids.add(resource_id)
                res_type = 'S3' if 's3' in str(resource_id).lower() or not str(resource_id).startswith(('i-', 'vol-', 'vpc-', 'sg-', 'rds-')) else 'Resource'
                affected_resources.append({
                    'id': resource_id,
                    'name': clean_name,
                    'type': res_type
                })

    return affected_resources


def _is_safe_operation(operation, allow_rollback=False):
    """Enforce Zero-Deletion Policy on dynamic boto3 calls."""
    if not operation or not isinstance(operation, str):
        return False
    op = operation.strip().lower()
    if allow_rollback and op in ('delete_public_access_block', 'delete_bucket_encryption', 'delete_bucket_tagging'):
        return True
    return not op.startswith(FORBIDDEN_OP_PREFIXES)


def _extract_json_from_bedrock(raw_text):
    """Parse JSON from Bedrock response, stripping optional markdown fences."""
    text = str(raw_text or '').strip()
    if '```json' in text:
        text = text.split('```json', 1)[1].split('```', 1)[0].strip()
    elif '```' in text:
        text = text.split('```', 1)[1].split('```', 1)[0].strip()
    return json.loads(text)


def generate_remediation_plan(recommendations, live_configs, default_region):
    """
    Use Amazon Bedrock to dynamically synthesize exact boto3 API remediation actions
    and exact reverse rollback actions from the selected recommendations and live
    captured resource configurations. Zero hardcoded rules.
    """
    if not recommendations:
        return []

    prompt = f"""You are an AWS Automation Engineer. Given the selected Well-Architected Framework recommendations and the EXACT live AWS resource configurations captured from the client's account, produce a strict JSON array of AWS API actions to remediate each recommendation.

## Selected Recommendations:
{json.dumps(recommendations, default=str)}

## Live Captured Resource Configurations (with exact regions & current settings):
{json.dumps(live_configs, default=str)}

## Default Region (if a resource has no region): {default_region}

## STRICT RULES:
1. ZERO DELETION POLICY: Never use delete_*, terminate_*, destroy_*, drop_*, remove_*, purge_*, deregister_*, or revoke_* operations in forward remediation.
2. Use ONLY real boto3 client service names and snake_case method names (e.g., s3.put_public_access_block, s3.put_bucket_versioning, ec2.modify_instance_attribute, rds.modify_db_instance, dynamodb.update_continuous_backups, logs.put_retention_policy, kms.enable_key_rotation, lambda.update_function_configuration).
3. Use ONLY exact resource IDs and regions from the Live Captured Resource Configurations above. Never invent resource IDs.
4. For EACH action, determine whether it is reversible in-place by AWS API:
   - If reversible: set "reversible": true and provide exact "rollback_action": {{"service": "...", "operation": "...", "params": {{...}}}} using the exact "before" state from the Live Captured Resource Configurations. (Note: if S3 PublicAccessBlock had _not_configured, rollback_action may use s3.delete_public_access_block with Bucket.)
   - If NOT reversible in-place by AWS (e.g., S3 Versioning cannot return to Unset once Enabled — only Suspended, or immutable VPC/encryption attributes): set "reversible": false (or explain exact limitation in "reversibility_note" and provide closest safe rollback if any, or null).
5. If a recommendation requires creating brand-new multi-resource infrastructure or cannot be safely executed via a single boto3 modify/put/update/enable call, set "auto_remediable": false, "service": "", "operation": "", "params": {{}}, "reversible": false, and explain why in "reversibility_note".
6. Output ONLY a valid JSON object with key "planned_actions" containing the array. No markdown or prose outside JSON.

## OUTPUT JSON FORMAT:
{{
  "planned_actions": [
    {{
      "recommendation_id": "REC-1",
      "recommendation_title": "...",
      "resource_id": "exact-id",
      "resource_type": "S3",
      "region": "ap-south-1",
      "auto_remediable": true,
      "service": "s3",
      "operation": "put_public_access_block",
      "params": {{ "Bucket": "exact-id", "PublicAccessBlockConfiguration": {{ "BlockPublicAcls": true, "IgnorePublicAcls": true, "BlockPublicPolicy": true, "RestrictPublicBuckets": true }} }},
      "summary": "Enable S3 Block Public Access on exact-id",
      "reversible": true,
      "reversibility_note": "Reversible: restores previous PublicAccessBlockConfiguration",
      "rollback_action": {{
        "service": "s3",
        "operation": "delete_public_access_block",
        "params": {{ "Bucket": "exact-id" }}
      }}
    }}
  ]
}}"""

    body_payload = {
        'anthropic_version': 'bedrock-2023-05-31',
        'max_tokens': 4096,
        'temperature': 0.0,
        'messages': [{'role': 'user', 'content': prompt}],
    }
    resp = bedrock_runtime.invoke_model(
        modelId=MODEL_ID,
        body=json.dumps(body_payload),
        contentType='application/json',
        accept='application/json',
    )
    resp_body = json.loads(resp['body'].read())
    ai_text = ''
    for block in resp_body.get('content', []):
        if block.get('type') == 'text':
            ai_text += block.get('text', '')
    parsed = _extract_json_from_bedrock(ai_text)
    actions = parsed.get('planned_actions', []) if isinstance(parsed, dict) else []
    for act in actions:
        if not act.get('region'):
            act['region'] = default_region
    return actions


def perform_rollback(credentials, region, backup_results, planned_actions=None, config_backup_key=None):
    """
    Execute REAL rollback in the client's AWS account using the saved rollback_action
    plan and exact S3 before-state receipt (config_backup_key), plus snapshot restore info.
    """
    rollback_results = []
    errors = []

    # Verify/load exact S3 before-state receipt if provided
    loaded_before_configs = None
    if config_backup_key:
        try:
            obj = s3_client.get_object(Bucket=BACKUPS_BUCKET, Key=config_backup_key)
            loaded_before_configs = json.loads(obj['Body'].read().decode('utf-8'))
            logger.info(f"Loaded exact before-state backup from s3://{BACKUPS_BUCKET}/{config_backup_key} ({len(loaded_before_configs)} resources)")
        except Exception as s3_err:
            logger.warning(f"Could not read config_backup_key {config_backup_key}: {s3_err}")

    # 1. Dynamically revert every reversible planned action in reverse order
    for act in reversed(planned_actions or []):
        res_id = act.get('resource_id', 'unknown')
        act_region = act.get('region') or region
        if not act.get('auto_remediable'):
            continue

        rb = act.get('rollback_action')
        if not act.get('reversible') or not rb or not rb.get('service') or not rb.get('operation'):
            rollback_results.append({
                'resource_type': act.get('resource_type', ''),
                'resource_id': res_id,
                'region': act_region,
                'rollback_status': 'not_reversible',
                'rollback_instruction': act.get('reversibility_note') or 'Action is non-reversible in-place by AWS.',
            })
            continue

        svc = rb['service']
        op = rb['operation']
        params = rb.get('params') or {}
        if not _is_safe_operation(op, allow_rollback=True):
            err_msg = f"Blocked unsafe rollback operation: {svc}.{op}"
            errors.append({'resource_id': res_id, 'region': act_region, 'error': err_msg})
            rollback_results.append({
                'resource_type': act.get('resource_type', ''),
                'resource_id': res_id,
                'region': act_region,
                'rollback_status': 'error',
                'error': err_msg,
            })
            continue

        try:
            client = get_client(svc, credentials, act_region)
            getattr(client, op)(**params)
            rollback_results.append({
                'resource_type': act.get('resource_type', ''),
                'resource_id': res_id,
                'region': act_region,
                'rollback_status': 'reverted',
                'operation': f"{svc}.{op}",
                'rollback_instruction': f"Reverted via {svc}.{op} in {act_region}",
            })
            logger.info(f"Reverted {res_id} in {act_region} via {svc}.{op}")
        except Exception as rb_err:
            err_msg = str(rb_err)
            errors.append({'resource_id': res_id, 'region': act_region, 'error': err_msg})
            rollback_results.append({
                'resource_type': act.get('resource_type', ''),
                'resource_id': res_id,
                'region': act_region,
                'rollback_status': 'error',
                'error': err_msg,
            })

    # 2. Include snapshot/AMI restore references from completed data backups
    for backup in backup_results or []:
        if backup.get('status') != 'completed':
            continue
        rollback_results.append({
            'resource_type': backup.get('resource_type'),
            'resource_id': backup.get('resource_id'),
            'region': backup.get('region', region),
            'backup_id': backup.get('backup_id'),
            'rollback_status': 'snapshot_available',
            'rollback_instruction': backup.get('restore_info') or f"Snapshot/Backup available: {backup.get('backup_id')}",
        })

    return {
        'rollback_results': rollback_results,
        'errors': errors,
        'config_backup_key': config_backup_key,
        'before_configs_verified': loaded_before_configs is not None,
    }


def execute_remediation(credentials, default_region, planned_actions):
    """
    Dynamically execute approved AWS API remediation actions against the assumed client role.
    Enforces Zero-Deletion Policy and returns real applied, skipped, and error lists.
    """
    applied = []
    skipped = []
    errors = []

    for act in planned_actions or []:
        res_id = act.get('resource_id', 'unknown')
        res_type = act.get('resource_type', '')
        act_region = act.get('region') or default_region

        if not act.get('auto_remediable'):
            skipped.append({
                'resource_id': res_id,
                'type': res_type,
                'region': act_region,
                'reason': act.get('reversibility_note') or 'Requires manual or IaC (CloudFormation/Terraform) deployment.',
            })
            continue

        svc = act.get('service', '').strip()
        op = act.get('operation', '').strip()
        params = act.get('params') or {}

        if not svc or not op:
            errors.append({'resource_id': res_id, 'region': act_region, 'error': 'Missing service or operation in action plan.'})
            continue

        if not _is_safe_operation(op, allow_rollback=False):
            errors.append({'resource_id': res_id, 'region': act_region, 'error': f'Blocked destructive operation "{svc}.{op}" under Zero-Deletion Policy.'})
            continue

        try:
            client = get_client(svc, credentials, act_region)
            if not hasattr(client, op):
                errors.append({'resource_id': res_id, 'region': act_region, 'error': f'Unsupported boto3 operation "{svc}.{op}".'})
                continue

            getattr(client, op)(**params)
            applied.append({
                'resource_id': res_id,
                'type': res_type,
                'region': act_region,
                'status': 'APPLIED',
                'operation': f"{svc}.{op}",
                'changes': [act.get('summary') or f"Executed {svc}.{op}"],
            })
            logger.info(f"Applied {svc}.{op} on {res_id} in {act_region}")
        except ClientError as ce:
            err_msg = f"{ce.response['Error']['Code']}: {ce.response['Error']['Message']}"
            logger.error(f"AWS ClientError executing {svc}.{op} on {res_id} in {act_region}: {err_msg}")
            errors.append({'resource_id': res_id, 'region': act_region, 'operation': f"{svc}.{op}", 'error': err_msg})
        except Exception as e:
            logger.error(f"Error executing {svc}.{op} on {res_id} in {act_region}: {e}")
            errors.append({'resource_id': res_id, 'region': act_region, 'operation': f"{svc}.{op}", 'error': str(e)})

    return {'applied': applied, 'skipped': skipped, 'errors': errors}


def send_notification(subject, message):
    """Send SNS notification about backup/rollback status."""
    if not SNS_TOPIC_ARN:
        return

    try:
        sns = boto3.client('sns')
        sns.publish(
            TopicArn=SNS_TOPIC_ARN,
            Subject=subject[:100],
            Message=message
        )
    except Exception as e:
        logger.warning(f"Failed to send notification: {str(e)}")


def lambda_handler(event, context):
    """
    Main handler for backup management.

    Actions:
    - 'backup' (default): Take backups of affected resources before changes
    - 'rollback': Restore from backups if deployment failed
    - 'deploy_success': Send success notification after deployment completes
    - 'status': Check backup status

    Input: {
        action: 'backup' | 'rollback' | 'deploy_success' | 'status',
        roleArn: client role ARN (with write permissions for backup),
        region: target region,
        scanId: scan identifier,
        recommendationId: recommendation identifier,
        recommendations: list of recommendations (for backup),
        architectureData: full architecture data (for backup),
        backupResult: previous backup results (for rollback)
    }
    """
    try:
        # Parse input
        if isinstance(event.get('body'), str):
            body = json.loads(event['body'])
        elif 'body' in event and isinstance(event['body'], dict):
            body = event['body']
        else:
            body = event

        action = body.get('action', 'backup')
        role_arn = body.get('roleArn')
        region = body.get('region', os.environ.get('AWS_REGION', 'ap-south-1'))
        scan_id = body.get('scanId', 'unknown')
        recommendation_id = body.get('recommendationId', '')
        external_id = body.get('externalId')

        # ROLLBACK ACTION
        if action == 'rollback':
            backup_obj = body.get('backupResult') or {}
            backup_results = backup_obj.get('backups', [])
            planned_actions = body.get('plannedActions') or backup_obj.get('planned_actions') or []
            config_backup_key = (
                body.get('configBackupKey')
                or backup_obj.get('config_export', {}).get('config_backup_key')
            )
            if not backup_results and not planned_actions and not config_backup_key:
                return {
                    'statusCode': 400,
                    'headers': {'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*'},
                    'body': json.dumps({'error': 'No backup manifest or planned actions provided for rollback'})
                }
            if not role_arn:
                return {
                    'statusCode': 400,
                    'headers': {'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*'},
                    'body': json.dumps({'error': 'Valid write/remediation roleArn is required to execute rollback'})
                }

            credentials = assume_client_role(role_arn, external_id)
            rb_outcome = perform_rollback(
                credentials, region, backup_results,
                planned_actions=planned_actions,
                config_backup_key=config_backup_key,
            )
            rollback_results = rb_outcome.get('rollback_results', [])
            rollback_errors = rb_outcome.get('errors', [])

            # Send notification
            send_notification(
                f"ArchLens ROLLBACK - Scan {scan_id}",
                f"Rollback executed for scan {scan_id}.\n"
                f"Results: {len(rollback_results)}, Errors: {len(rollback_errors)}\n"
                f"Details: {json.dumps(rb_outcome, indent=2, default=str)}"
            )

            # Audit log
            try:
                audit_table = dynamodb.Table(AUDIT_TABLE)
                audit_table.put_item(Item={
                    'auditId': f"rollback-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}",
                    'timestamp': datetime.utcnow().isoformat(),
                    'action': 'ROLLBACK_EXECUTED',
                    'scanId': scan_id,
                    'resourceCount': len(rollback_results),
                    'errorCount': len(rollback_errors),
                    'details': json.dumps(rb_outcome, default=str)[:5000]
                })
            except Exception:
                pass

            return {
                'statusCode': 200,
                'headers': {'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*'},
                'body': json.dumps({
                    'status': 'rollback_completed' if not rollback_errors else 'rollback_partial',
                    'scanId': scan_id,
                    'rollback_results': rollback_results,
                    'errors': rollback_errors,
                    'config_backup_key': config_backup_key,
                    'timestamp': datetime.utcnow().isoformat()
                }, default=str)
            }

        # DEPLOY ACTION — Execute real dynamic remediations in client account
        if action == 'deploy':
            planned_actions = body.get('plannedActions') or body.get('backupResult', {}).get('planned_actions') or []
            logger.info(f"Executing dynamic deployment ({len(planned_actions)} planned actions) for role: {role_arn}")
            credentials = assume_client_role(role_arn, external_id) if role_arn else None
            if not credentials:
                return {
                    'statusCode': 400,
                    'headers': {'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*'},
                    'body': json.dumps({'error': 'Valid write/remediation roleArn is required to deploy changes'})
                }

            if not planned_actions and body.get('recommendations'):
                arch_data = body.get('architectureData') or {}
                affected = identify_resources_to_backup(body.get('recommendations', []), arch_data)
                live_cfgs = [_capture_live_resource_config(credentials, r, region) for r in affected]
                planned_actions = generate_remediation_plan(body.get('recommendations', []), live_cfgs, region)

            deploy_result = execute_remediation(credentials, region, planned_actions)
            applied_list = deploy_result.get('applied', [])
            errors_list = deploy_result.get('errors', [])
            skipped_list = deploy_result.get('skipped', [])

            if errors_list and not applied_list:
                deploy_status = 'failed'
            elif errors_list:
                deploy_status = 'partial'
            else:
                deploy_status = 'deployed'

            # Send SNS notification
            send_notification(
                f"ArchLens Deployment {deploy_status.upper()} - Scan {scan_id}",
                f"Deployment {deploy_status} for scan {scan_id}.\n\n"
                f"Applied: {len(applied_list)}, Skipped: {len(skipped_list)}, Errors: {len(errors_list)}\n"
                f"Details:\n{json.dumps(deploy_result, indent=2, default=str)}\n"
                f"Timestamp: {datetime.utcnow().isoformat()}"
            )

            # Audit log
            try:
                audit_table = dynamodb.Table(AUDIT_TABLE)
                audit_table.put_item(Item={
                    'auditId': f"deploy-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}",
                    'timestamp': datetime.utcnow().isoformat(),
                    'action': f'DEPLOYMENT_{deploy_status.upper()}',
                    'scanId': scan_id,
                    'appliedCount': len(applied_list),
                    'errorCount': len(errors_list),
                    'details': json.dumps(deploy_result, default=str)[:5000]
                })
            except Exception as ae:
                logger.warning(f"Audit log error: {ae}")

            return {
                'statusCode': 200,
                'headers': {'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*'},
                'body': json.dumps({
                    'status': deploy_status,
                    'scanId': scan_id,
                    'result': deploy_result,
                    'timestamp': datetime.utcnow().isoformat()
                }, default=str)
            }

        # DEPLOY SUCCESS ACTION — Send success notification
        if action == 'deploy_success':
            recommendation_count = body.get('recommendationCount', 0)
            deployment_duration = body.get('deploymentDuration', 'N/A')

            send_notification(
                f"ArchLens Deployment Successful ✅ - Scan {scan_id}",
                f"Deployment completed successfully for scan {scan_id}.\n\n"
                f"Recommendations applied: {recommendation_count}\n"
                f"Duration: {deployment_duration}\n"
                f"Timestamp: {datetime.utcnow().isoformat()}\n\n"
                f"All changes have been applied. Your architecture has been optimized "
                f"according to AWS Well-Architected Framework recommendations.\n\n"
                f"Backups are available for rollback if needed."
            )

            # Audit log
            try:
                audit_table = dynamodb.Table(AUDIT_TABLE)
                audit_table.put_item(Item={
                    'auditId': f"deploy-success-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}",
                    'timestamp': datetime.utcnow().isoformat(),
                    'action': 'DEPLOYMENT_SUCCESS',
                    'scanId': scan_id,
                    'recommendationId': recommendation_id,
                    'recommendationCount': recommendation_count,
                    'duration': deployment_duration
                })
            except Exception as e:
                logger.warning(f"Failed to write audit log: {str(e)}")

            return {
                'statusCode': 200,
                'headers': {
                    'Content-Type': 'application/json',
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'POST,OPTIONS',
                    'Access-Control-Allow-Headers': 'Content-Type,Authorization'
                },
                'body': json.dumps({
                    'status': 'success_notification_sent',
                    'scanId': scan_id,
                    'timestamp': datetime.utcnow().isoformat()
                }, default=str)
            }

        # DEPLOY FAILED ACTION — Send failure notification
        if action == 'deploy_failed':
            error_message = body.get('errorMessage', 'Unknown error')

            send_notification(
                f"ArchLens Deployment FAILED ❌ - Scan {scan_id}",
                f"Deployment FAILED for scan {scan_id}.\n\n"
                f"Error: {error_message}\n"
                f"Timestamp: {datetime.utcnow().isoformat()}\n\n"
                f"Rollback has been initiated. Backups are available.\n"
                f"Please review the error and retry or perform manual rollback."
            )

            # Audit log
            try:
                audit_table = dynamodb.Table(AUDIT_TABLE)
                audit_table.put_item(Item={
                    'auditId': f"deploy-failed-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}",
                    'timestamp': datetime.utcnow().isoformat(),
                    'action': 'DEPLOYMENT_FAILED',
                    'scanId': scan_id,
                    'recommendationId': recommendation_id,
                    'errorMessage': error_message[:500]
                })
            except Exception as e:
                logger.warning(f"Failed to write audit log: {str(e)}")

            return {
                'statusCode': 200,
                'headers': {
                    'Content-Type': 'application/json',
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'POST,OPTIONS',
                    'Access-Control-Allow-Headers': 'Content-Type,Authorization'
                },
                'body': json.dumps({
                    'status': 'failure_notification_sent',
                    'scanId': scan_id,
                    'timestamp': datetime.utcnow().isoformat()
                }, default=str)
            }

        # BACKUP ACTION (default)
        recommendations = body.get('recommendations', [])
        architecture_data = body.get('architectureData', {})

        # Step Functions integration: unpack from analysisResult and discoveryResult
        if body.get('analysisResult'):
            ar = body['analysisResult']
            ar_data = json.loads(ar['body']) if isinstance(ar.get('body'), str) else ar.get('body', ar)
            if isinstance(ar_data, dict):
                if not recommendations and ar_data.get('analysis', {}).get('recommendations'):
                    recommendations = ar_data['analysis']['recommendations']
                elif not recommendations and ar_data.get('recommendations'):
                    recommendations = ar_data['recommendations']
                if not architecture_data and ar_data.get('architectureData'):
                    architecture_data = ar_data['architectureData']
                if scan_id == 'unknown' and ar_data.get('scanId'):
                    scan_id = ar_data['scanId']
                if not recommendation_id and ar_data.get('recommendationId'):
                    recommendation_id = ar_data['recommendationId']

        if body.get('discoveryResult'):
            dr = body['discoveryResult']
            dr_data = json.loads(dr['body']) if isinstance(dr.get('body'), str) else dr.get('body', dr)
            if isinstance(dr_data, dict):
                if not architecture_data and dr_data.get('resources'):
                    architecture_data = dr_data
                if scan_id == 'unknown' and dr_data.get('scanId'):
                    scan_id = dr_data['scanId']

        # Fetch data from S3 if not provided directly
        if not recommendations and recommendation_id:
            try:
                s3_response = s3_client.get_object(
                    Bucket=DATA_BUCKET,
                    Key=f"reports/{recommendation_id}.json"
                )
                report_data = json.loads(s3_response['Body'].read())
                recommendations = report_data.get('analysis', {}).get('recommendations', [])
                architecture_data = report_data.get('architectureData', architecture_data)
            except ClientError:
                pass

        if not architecture_data and scan_id != 'unknown':
            try:
                s3_response = s3_client.get_object(
                    Bucket=DATA_BUCKET,
                    Key=f"scan-results/{scan_id}.json"
                )
                architecture_data = json.loads(s3_response['Body'].read())
            except ClientError:
                pass

        # Identify resources that need backup
        affected_resources = identify_resources_to_backup(recommendations, architecture_data)

        # Only if no specific affected resources identified AND no recommendations were passed, fallback
        if not affected_resources and not recommendations:
            all_resources = architecture_data.get('resources', [])
            stateful_types = ['EC2', 'RDS', 'Aurora', 'DynamoDB', 'EBS']
            affected_resources = [r for r in all_resources if r.get('type') in stateful_types]

        logger.info(f"Taking backups for {len(affected_resources)} resources")

        # Assume client role for backup operations
        credentials = None
        if role_arn:
            credentials = assume_client_role(role_arn, external_id)

        # Perform backups based on resource type
        backup_results = []
        for resource in affected_resources:
            resource_type = resource.get('type', '')
            resource_id = resource.get('id', '')
            resource_region = resource.get('region', region)

            if not credentials:
                backup_results.append({
                    'resource_type': resource_type,
                    'resource_id': resource_id,
                    'backup_type': 'ConfigExport',
                    'status': 'config_only',
                    'note': 'No write role provided - configuration exported only'
                })
                continue

            if resource_type == 'EC2':
                result = backup_ec2_instance(credentials, resource_region, resource_id, scan_id)
                backup_results.append(result)

            elif resource_type in ('RDS', 'Aurora'):
                result = backup_rds_instance(credentials, resource_region, resource_id, scan_id)
                backup_results.append(result)

            elif resource_type == 'DynamoDB':
                result = backup_dynamodb_table(credentials, resource_region, resource_id, scan_id)
                backup_results.append(result)

            elif resource_type == 'EBS':
                result = backup_ebs_volume(credentials, resource_region, resource_id, scan_id)
                backup_results.append(result)

        # Always export complete live configuration regardless of backup type
        account_id = _extract_account_id(role_arn, architecture_data)
        config_export_full = export_resource_configuration(
            credentials, region, affected_resources, scan_id, account_id=account_id
        )
        live_configs = config_export_full.get('configs', [])
        config_export = {
            'config_backup_key': config_export_full.get('config_backup_key'),
            'resources_exported': config_export_full.get('resources_exported', 0),
            'bucket': config_export_full.get('bucket'),
        }

        # Generate dynamic AWS API Change Set Preview (Reversible vs Non-Reversible) — NO changes applied yet
        planned_actions = []
        plan_error = None
        if recommendations:
            try:
                planned_actions = generate_remediation_plan(recommendations, live_configs, region)
            except Exception as pe:
                plan_error = str(pe)
                logger.error(f"Failed to generate dynamic remediation plan: {pe}")

        # Build summary
        successful = sum(1 for b in backup_results if b.get('status') == 'completed')
        failed = sum(1 for b in backup_results if b.get('status') == 'failed')

        backup_summary = {
            'scanId': scan_id,
            'accountId': account_id,
            'timestamp': datetime.utcnow().isoformat(),
            'total_resources': len(affected_resources),
            'backups_taken': successful,
            'backups_failed': failed,
            'config_exported': True,
            'config_export': config_export,
            'backups': backup_results,
            'planned_actions': planned_actions,
            'plan_error': plan_error,
            'backup_vault': BACKUP_VAULT,
            'rollback_available': successful > 0 or config_export.get('resources_exported', 0) > 0
        }

        # Save backup manifest to S3 (scoped by accountId + scanId)
        manifest_key = f"rollback-data/{account_id}/{scan_id}-backup-manifest.json"
        s3_client.put_object(
            Bucket=BACKUPS_BUCKET,
            Key=manifest_key,
            Body=json.dumps(backup_summary, default=str, indent=2),
            ContentType='application/json'
        )

        # Send notification only for rollback/failure — NOT for regular backup
        # Success notification is sent separately via 'deploy_success' action
        if failed > 0:
            send_notification(
                f"ArchLens Backup Warning - Scan {scan_id}",
                f"Some backups failed for scan {scan_id}.\n"
                f"Backups taken: {successful}/{len(affected_resources)}\n"
                f"Failed: {failed}\n"
                f"Config exported: {config_export.get('resources_exported', 0)} resources\n"
                f"Manifest: s3://{BACKUPS_BUCKET}/{manifest_key}"
            )

        # Audit log
        try:
            audit_table = dynamodb.Table(AUDIT_TABLE)
            audit_table.put_item(Item={
                'auditId': f"backup-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}",
                'timestamp': datetime.utcnow().isoformat(),
                'action': 'BACKUP_COMPLETED',
                'scanId': scan_id,
                'recommendationId': recommendation_id,
                'totalResources': len(affected_resources),
                'successful': successful,
                'failed': failed,
                'manifestKey': manifest_key
            })
        except Exception as e:
            logger.warning(f"Failed to write audit log: {str(e)}")

        return {
            'statusCode': 200,
            'headers': {
                'Content-Type': 'application/json',
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Methods': 'POST,OPTIONS',
                'Access-Control-Allow-Headers': 'Content-Type,Authorization'
            },
            'body': json.dumps(backup_summary, default=str)
        }

    except ClientError as e:
        logger.error(f"AWS Error in backup manager: {e.response['Error']['Message']}")
        return {
            'statusCode': 500,
            'headers': {'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*'},
            'body': json.dumps({'error': f"AWS Error: {e.response['Error']['Message']}"})
        }
    except Exception as e:
        logger.error(f"Unexpected error in backup manager: {str(e)}")
        return {
            'statusCode': 500,
            'headers': {'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*'},
            'body': json.dumps({'error': f"Internal error: {str(e)}"})
        }
