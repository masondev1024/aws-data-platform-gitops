# The CloudFormation stack owns all seven subnets and their routes. Only the
# application root loads these overrides. Keep historical Terraform addresses.
locals {
  public_subnet_cidrs         = []
  private_worker_subnet_cidrs = []
  private_db_subnet_cidrs     = []
}
resource "aws_subnet" "public" { count = 0 }
resource "aws_subnet" "workers" { count = 0 }
resource "aws_subnet" "private_db" { count = 0 }
resource "aws_route_table" "public" { count = 0 }
resource "aws_route_table" "private_db" { count = 0 }
resource "aws_route_table_association" "public" {
  count          = 0
  route_table_id = aws_route_table.public[count.index].id
}
resource "aws_route_table_association" "private_db" {
  count          = 0
  route_table_id = aws_route_table.private_db[count.index].id
}
resource "aws_route_table_association" "workers" { count = 0 }
resource "aws_db_subnet_group" "mysql" { subnet_ids = local.db_ids }
resource "aws_eks_cluster" "lab" {
  encryption_config {
    resources = ["secrets"]
    provider {
      key_arn = data.aws_kms_key.eks.arn
    }
  }
  vpc_config {
    subnet_ids              = local.worker_ids
    security_group_ids      = [aws_security_group.private_operator_api.id]
    endpoint_private_access = true
    endpoint_public_access  = false
  }
}
resource "aws_eks_node_group" "lab" { subnet_ids = local.worker_ids }

resource "aws_iam_role" "aws_load_balancer_controller" {
  permissions_boundary = "arn:aws:iam::${var.aws_account_id}:policy/drill-${var.session_id}-ControllerLimit"
}

resource "aws_iam_role" "argo_rollouts_cloudwatch" {
  permissions_boundary = "arn:aws:iam::${var.aws_account_id}:policy/drill-${var.session_id}-MetricsLimit"
}

resource "aws_db_instance" "mysql_primary" {
  db_name           = "raffle_db"
  storage_encrypted = true
}
