terraform {
  backend "s3" {}
}

variable "foundation_stack_id" {
  type = string
}

variable "max_session_hours" {
  type = number
  validation {
    condition     = var.max_session_hours == 8
    error_message = "Recovery uses a single eight-hour window including two hours for cleanup."
  }
}

variable "cost_budget_usd" {
  type = number
  validation {
    condition     = var.cost_budget_usd > 0
    error_message = "Supply the parent's approved total budget."
  }
}

data "aws_cloudformation_stack" "foundation" {
  name = var.foundation_stack_id
  lifecycle {
    postcondition {
      condition = (
        self.id == var.foundation_stack_id &&
        startswith(self.id, "arn:aws:cloudformation:ap-northeast-2:${var.aws_account_id}:stack/") &&
        self.outputs["FoundationStackId"] == self.id &&
        self.outputs["SessionId"] == var.session_id && self.outputs["ApprovalId"] == var.approval_id &&
        self.outputs["VpcId"] == var.lab_vpc_id && self.outputs["KmsKeyArn"] == var.eks_secrets_key_arn &&
        self.outputs["RunnerPrivateCidr"] == var.private_operator_cidr &&
        self.outputs["ProbePrivateIp"] == var.management_probe_ip &&
        self.outputs["WorkerRouteTableAId"] == var.worker_route_table_id &&
        self.outputs["NatGatewayAId"] == var.nat_gateway_id &&
        var.availability_zones == tolist([self.outputs["AvailabilityZoneA"], self.outputs["AvailabilityZoneB"]]) &&
        data.aws_caller_identity.current.arn == "arn:aws:sts::${var.aws_account_id}:assumed-role/${basename(self.outputs["RunnerRoleArn"])}/${self.outputs["RunnerInstanceId"]}"
      )
      error_message = "The operator and inputs must belong to this exact Seoul foundation."
    }
  }
}

locals {
  foundation = data.aws_cloudformation_stack.foundation.outputs
  worker_ids = [local.foundation.WorkloadSubnetAId, local.foundation.WorkloadSubnetBId]
  db_ids     = [local.foundation.DbSubnetAId, local.foundation.DbSubnetBId]
}

resource "aws_vpc_security_group_ingress_rule" "db_mysql_from_runner" {
  security_group_id            = aws_security_group.db.id
  referenced_security_group_id = local.foundation.RunnerSecurityGroupId
  ip_protocol                  = "tcp"
  from_port                    = 3306
  to_port                      = 3306
  description                  = "Session SSM runner to the private MySQL service"
}

output "db_name" {
  value = aws_db_instance.mysql_primary.db_name
}

output "foundation_stack_id" {
  value = var.foundation_stack_id
}
