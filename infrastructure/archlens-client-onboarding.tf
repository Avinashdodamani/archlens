# ArchLens - Read-Only Cross-Account Role for Architecture Discovery & Visualization
# Deploy this module in your target AWS account to grant ArchLens read-only access.

terraform {
  required_version = ">= 1.0.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 4.0.0"
    }
  }
}

variable "archlens_account_id" {
  type        = string
  default     = "515554959344"
  description = "AWS Account ID of the ArchLens platform"
}

variable "external_id" {
  type        = string
  default     = ""
  description = "Optional External ID for confused-deputy protection"
}

data "aws_iam_policy_document" "archlens_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type = "AWS"
      identifiers = [
        "arn:aws:iam::${var.archlens_account_id}:role/archlens-lambda-execution-role",
        "arn:aws:iam::${var.archlens_account_id}:root"
      ]
    }

    dynamic "condition" {
      for_each = var.external_id != "" ? [var.external_id] : []
      content {
        test     = "StringEquals"
        variable = "sts:ExternalId"
        values   = [condition.value]
      }
    }
  }
}

resource "aws_iam_role" "archlens_client_role" {
  name                 = "ArchLens-Client-Scan-Role"
  description          = "Allows ArchLens to discover and visualize architecture in this account (100% read-only)"
  assume_role_policy   = data.aws_iam_policy_document.archlens_assume_role.json
  managed_policy_arns = [
    "arn:aws:iam::aws:policy/SecurityAudit",
    "arn:aws:iam::aws:policy/ReadOnlyAccess"
  ]

  tags = {
    ManagedBy = "ArchLens"
    Purpose   = "CloudArchitectureOptimization"
  }
}

output "role_arn" {
  description = "The Role ARN to enter in the ArchLens dashboard"
  value       = aws_iam_role.archlens_client_role.arn
}
