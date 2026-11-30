provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.aws_account_id]

  default_tags {
    tags = local.tags
  }
}

locals {
  name_prefix = "kyobo-${var.session_id}"
  public_subnet_cidrs = [
    cidrsubnet(var.session_subnet_cidr, 4, 0),
    cidrsubnet(var.session_subnet_cidr, 4, 1),
  ]
  private_worker_subnet_cidrs = [for n in [4, 5] : cidrsubnet(var.session_subnet_cidr, 4, n)]
  private_db_subnet_cidrs = [
    cidrsubnet(var.session_subnet_cidr, 4, 8),
    cidrsubnet(var.session_subnet_cidr, 4, 9),
  ]

  tags = {
    Project       = "kyobo-platform-live-lab"
    Session       = var.session_id
    Approval      = var.approval_id
    Operator      = var.operator_name
    CostBudgetUSD = tostring(var.cost_budget_usd)
    MaxHours      = tostring(var.max_session_hours)
    Recovery      = var.recovery_contact
    ManagedBy     = "terraform"
    Scope         = "ephemeral-lane-e"
  }
}

data "aws_caller_identity" "current" {}

data "tls_certificate" "eks_oidc" {
  url = aws_eks_cluster.lab.identity[0].oidc[0].issuer
}

ephemeral "aws_secretsmanager_secret_version" "db_master_password" {
  secret_id     = var.db_master_password_secret_id
  version_stage = var.db_master_password_secret_version_stage
}

resource "terraform_data" "approval_gate" {
  input = {
    account_id  = var.aws_account_id
    approval_id = var.approval_id
    region      = var.aws_region
    session_id  = var.session_id
  }

  lifecycle {
    precondition {
      condition = (
        data.aws_vpc.lab.owner_id == var.aws_account_id && !data.aws_vpc.lab.default &&
        data.aws_vpc.lab.enable_dns_support && data.aws_vpc.lab.enable_dns_hostnames &&
        data.aws_route_table.workers.owner_id == var.aws_account_id &&
        data.aws_route_table.workers.vpc_id == var.lab_vpc_id &&
        data.aws_nat_gateway.egress.vpc_id == var.lab_vpc_id &&
        data.aws_nat_gateway.egress.state == "available" && data.aws_nat_gateway.egress.connectivity_type == "public" &&
        anytrue([for r in data.aws_route_table.workers.routes : r.cidr_block == "0.0.0.0/0" && r.nat_gateway_id == var.nat_gateway_id])
      )
      error_message = "Use the approved non-default VPC with EKS DNS and an existing private route table pointing to the approved available public NAT in this VPC."
    }
    precondition {
      condition = (
        data.aws_kms_key.eks.arn == var.eks_secrets_key_arn &&
        data.aws_kms_key.eks.key_manager == "CUSTOMER" && data.aws_kms_key.eks.key_state == "Enabled" &&
        data.aws_kms_key.eks.key_spec == "SYMMETRIC_DEFAULT" && data.aws_kms_key.eks.key_usage == "ENCRYPT_DECRYPT"
      )
      error_message = "EKS needs an enabled same-account regional customer-managed symmetric encryption key."
    }
    precondition {
      condition     = var.apply_approval_phrase == "APPROVED_FOR_EPHEMERAL_APPLY"
      error_message = "Apply is blocked. Keep using backendless init/validate only until the leader records SS0, account, region, and cost approval."
    }
    precondition {
      condition     = data.aws_caller_identity.current.account_id == var.aws_account_id
      error_message = "The active AWS account does not match aws_account_id."
    }
  }
}

data "aws_vpc" "lab" {
  id = var.lab_vpc_id
}

data "aws_internet_gateway" "lab" {
  filter {
    name   = "attachment.vpc-id"
    values = [var.lab_vpc_id]
  }
}

data "aws_route_table" "workers" {
  route_table_id = var.worker_route_table_id
}

data "aws_nat_gateway" "egress" {
  id = var.nat_gateway_id
}

data "aws_kms_key" "eks" {
  key_id = var.eks_secrets_key_arn
}

resource "aws_subnet" "public" {
  count = 2

  vpc_id                  = data.aws_vpc.lab.id
  cidr_block              = local.public_subnet_cidrs[count.index]
  availability_zone       = var.availability_zones[count.index]
  map_public_ip_on_launch = false

  tags = {
    Name                                         = "${local.name_prefix}-public-${count.index + 1}"
    "kubernetes.io/role/elb"                     = "1"
    "kubernetes.io/cluster/${local.name_prefix}" = "shared"
  }
  depends_on = [terraform_data.approval_gate]
}

resource "aws_subnet" "workers" {
  count = 2

  vpc_id                  = data.aws_vpc.lab.id
  cidr_block              = local.private_worker_subnet_cidrs[count.index]
  availability_zone       = var.availability_zones[count.index]
  map_public_ip_on_launch = false

  tags = {
    Name = "${local.name_prefix}-workers-${count.index + 1}"
  }
  depends_on = [terraform_data.approval_gate]
}

resource "aws_route_table_association" "workers" {
  count          = length(aws_subnet.workers)
  subnet_id      = aws_subnet.workers[count.index].id
  route_table_id = data.aws_route_table.workers.id
}

resource "aws_subnet" "private_db" {
  count = 2

  vpc_id                  = data.aws_vpc.lab.id
  cidr_block              = local.private_db_subnet_cidrs[count.index]
  availability_zone       = var.availability_zones[count.index]
  map_public_ip_on_launch = false

  tags = {
    Name = "${local.name_prefix}-private-db-${count.index + 1}"
  }
  depends_on = [terraform_data.approval_gate]
}

resource "aws_route_table" "private_db" {
  vpc_id = data.aws_vpc.lab.id

  tags = {
    Name = "${local.name_prefix}-private-db-local-only"
  }
  depends_on = [terraform_data.approval_gate]
}

resource "aws_route_table_association" "private_db" {
  count = length(aws_subnet.private_db)

  subnet_id      = aws_subnet.private_db[count.index].id
  route_table_id = aws_route_table.private_db.id
}

resource "aws_db_subnet_group" "mysql" {
  name       = "${local.name_prefix}-mysql"
  subnet_ids = aws_subnet.private_db[*].id

  tags = {
    Name = "${local.name_prefix}-mysql"
  }
}

resource "aws_route_table" "public" {
  vpc_id = data.aws_vpc.lab.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = data.aws_internet_gateway.lab.id
  }

  tags = {
    Name = "${local.name_prefix}-public"
  }
  depends_on = [terraform_data.approval_gate]
}

resource "aws_route_table_association" "public" {
  count = length(aws_subnet.public)

  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

resource "aws_iam_role" "eks_cluster" {
  name = "${local.name_prefix}-eks-cluster"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = "sts:AssumeRole"
      Effect = "Allow"
      Principal = {
        Service = "eks.amazonaws.com"
      }
    }]
  })

  depends_on = [terraform_data.approval_gate]
}

resource "aws_iam_role_policy_attachment" "eks_cluster" {
  role       = aws_iam_role.eks_cluster.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
}

resource "aws_security_group" "private_operator_api" {
  name        = "${local.name_prefix}-private-api"
  description = "Private operator access to the EKS control plane"
  vpc_id      = data.aws_vpc.lab.id
  egress      = []

  ingress {
    description = "Session operator and watchdog"
    protocol    = "tcp"
    from_port   = 443
    to_port     = 443
    cidr_blocks = [var.private_operator_cidr]
  }

  tags       = { Name = "${local.name_prefix}-private-api" }
  depends_on = [terraform_data.approval_gate]
}

resource "aws_eks_cluster" "lab" {
  name     = local.name_prefix
  role_arn = aws_iam_role.eks_cluster.arn
  version  = var.eks_kubernetes_version

  vpc_config {
    subnet_ids              = aws_subnet.workers[*].id
    security_group_ids      = [aws_security_group.private_operator_api.id]
    endpoint_private_access = true
    endpoint_public_access  = false
  }

  encryption_config {
    resources = ["secrets"]
    provider {
      key_arn = data.aws_kms_key.eks.arn
    }
  }

  access_config {
    authentication_mode                         = "API_AND_CONFIG_MAP"
    bootstrap_cluster_creator_admin_permissions = true
  }

  upgrade_policy {
    support_type = "STANDARD"
  }

  depends_on = [aws_iam_role_policy_attachment.eks_cluster, aws_route_table_association.workers]

  tags = {
    Name = local.name_prefix
  }
}

resource "aws_iam_role" "eks_node" {
  name = "${local.name_prefix}-node"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = "sts:AssumeRole"
      Effect = "Allow"
      Principal = {
        Service = "ec2.amazonaws.com"
      }
    }]
  })

  depends_on = [terraform_data.approval_gate]
}

resource "aws_iam_role_policy_attachment" "eks_worker_node" {
  role       = aws_iam_role.eks_node.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy"
}

resource "aws_iam_role_policy_attachment" "eks_cni" {
  role       = aws_iam_role.eks_node.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy"
}

resource "aws_iam_role_policy_attachment" "ecr_readonly" {
  role       = aws_iam_role.eks_node.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
}

resource "aws_eks_node_group" "lab" {
  cluster_name    = aws_eks_cluster.lab.name
  node_group_name = "${local.name_prefix}-managed"
  node_role_arn   = aws_iam_role.eks_node.arn
  subnet_ids      = aws_subnet.workers[*].id
  instance_types  = [var.eks_node_instance_type]
  capacity_type   = "ON_DEMAND"
  disk_size       = 20

  scaling_config {
    desired_size = var.eks_node_desired_size
    max_size     = var.eks_node_max_size
    min_size     = var.eks_node_min_size
  }

  update_config {
    max_unavailable = 1
  }

  # Keep private NAT egress routing available until the managed node group is fully deleted.
  # Nodes need outbound access for bootstrap/image pulls, and Terraform reverses this
  # dependency during destroy so route associations are not removed while nodes drain.
  depends_on = [
    aws_iam_role_policy_attachment.eks_worker_node,
    aws_iam_role_policy_attachment.eks_cni,
    aws_iam_role_policy_attachment.ecr_readonly,
    aws_route_table_association.workers,
  ]

  tags = {
    Name = "${local.name_prefix}-managed"
  }
}

resource "aws_security_group" "db" {
  name        = "${local.name_prefix}-db"
  description = "Allow MySQL only from the default EKS managed-node security group path."
  vpc_id      = data.aws_vpc.lab.id
  egress      = []

  tags = {
    Name = "${local.name_prefix}-db"
  }

  depends_on = [terraform_data.approval_gate]
}

resource "aws_vpc_security_group_ingress_rule" "db_mysql_from_eks_nodes" {
  security_group_id            = aws_security_group.db.id
  referenced_security_group_id = aws_eks_cluster.lab.vpc_config[0].cluster_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 3306
  to_port                      = 3306
  description                  = "MySQL from EKS managed nodes using the supported default VPC CNI security group path."
}

resource "aws_security_group" "db_fenced" {
  name        = "${local.name_prefix}-db-fenced"
  description = "No-ingress security group used to fence the old writer before application writes resume."
  vpc_id      = data.aws_vpc.lab.id
  egress      = []

  tags = {
    Name = "${local.name_prefix}-db-fenced"
  }

  depends_on = [terraform_data.approval_gate]
}

resource "aws_db_instance" "mysql_primary" {
  identifier        = "${local.name_prefix}-mysql-primary"
  allocated_storage = 20
  storage_type      = "gp3"
  storage_encrypted = true
  engine            = "mysql"
  engine_version    = "8.4"
  instance_class    = "db.t3.small"

  db_subnet_group_name   = aws_db_subnet_group.mysql.name
  vpc_security_group_ids = [aws_security_group.db.id]
  publicly_accessible    = false
  multi_az               = true
  network_type           = "IPV4"

  username            = var.db_username
  password_wo         = ephemeral.aws_secretsmanager_secret_version.db_master_password.secret_string
  password_wo_version = var.db_password_wo_version

  backup_retention_period  = 1
  copy_tags_to_snapshot    = true
  deletion_protection      = false
  delete_automated_backups = true

  # Ephemeral live-lab cleanup must be able to destroy the primary without
  # leaving a final snapshot that can exceed the approved planning ceiling.
  # New short-lived labs must fail rather than enroll in paid extended support.
  engine_lifecycle_support = "open-source-rds-extended-support-disabled"

  skip_final_snapshot = true

  tags = {
    Name = "${local.name_prefix}-mysql-primary"
  }

  depends_on = [
    aws_eks_node_group.lab,
    aws_route_table_association.private_db,
  ]
}

resource "aws_db_instance" "mysql_reader" {
  engine_lifecycle_support = "open-source-rds-extended-support-disabled"

  identifier = "${local.name_prefix}-mysql-reader"
  # The provider requires the source ARN when a DB subnet group is specified.
  replicate_source_db = aws_db_instance.mysql_primary.arn
  instance_class      = "db.t3.small"
  # Read replicas inherit encryption from their source; state this explicitly so
  # Terraform does not interpret the inherited encryption as drift and replace it.
  storage_encrypted = true

  db_subnet_group_name   = aws_db_subnet_group.mysql.name
  vpc_security_group_ids = [aws_security_group.db.id]
  availability_zone      = var.availability_zones[0]
  publicly_accessible    = false
  multi_az               = false
  network_type           = "IPV4"

  copy_tags_to_snapshot    = true
  deletion_protection      = false
  delete_automated_backups = true

  # Ephemeral live-lab cleanup must be able to destroy the replica without
  # leaving a final snapshot that can exceed the approved planning ceiling.
  skip_final_snapshot = true

  tags = {
    Name = "${local.name_prefix}-mysql-reader"
  }
}

resource "aws_ecr_repository" "app" {
  name                 = "${local.name_prefix}/data-pipeline-app"
  image_tag_mutability = "IMMUTABLE"
  # This repository name includes the unique session ID; Terraform destroy may
  # remove only this session's image layers so cleanup cannot stall on test tags.
  force_delete = true

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }

  tags = {
    Name = "${local.name_prefix}-app"
  }

  depends_on = [terraform_data.approval_gate]
}

resource "aws_iam_openid_connect_provider" "eks" {
  url             = aws_eks_cluster.lab.identity[0].oidc[0].issuer
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = [data.tls_certificate.eks_oidc.certificates[0].sha1_fingerprint]

  tags = {
    Name = "${local.name_prefix}-oidc"
  }
}

resource "aws_iam_policy" "aws_load_balancer_controller" {
  name        = "${local.name_prefix}-aws-load-balancer-controller"
  description = "Scoped bootstrap policy for the AWS Load Balancer Controller in the ephemeral validation cluster."
  # EC2 authorizes CreateSecurityGroup against both the new SG and its VPC. Scope the VPC
  # resource to this session VPC and require the exact cluster tag on the new SG; later SG
  # rule changes and deletion remain constrained by VPC and cluster-resource tags.
  policy = templatefile("${path.module}/policies/aws-load-balancer-controller-policy.json", {
    region       = var.aws_region
    account      = var.aws_account_id
    cluster_name = aws_eks_cluster.lab.name
    vpc_arn      = data.aws_vpc.lab.arn
  })

  depends_on = [terraform_data.approval_gate]
}

resource "aws_iam_role" "aws_load_balancer_controller" {
  name = "${local.name_prefix}-aws-load-balancer-controller"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = "sts:AssumeRoleWithWebIdentity"
      Effect = "Allow"
      Principal = {
        Federated = aws_iam_openid_connect_provider.eks.arn
      }
      Condition = {
        StringEquals = {
          "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:aud" = "sts.amazonaws.com"
          "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:sub" = "system:serviceaccount:kube-system:aws-load-balancer-controller"
        }
      }
    }]
  })

  depends_on = [terraform_data.approval_gate]
}

resource "aws_iam_role_policy_attachment" "aws_load_balancer_controller" {
  role       = aws_iam_role.aws_load_balancer_controller.name
  policy_arn = aws_iam_policy.aws_load_balancer_controller.arn
}

resource "aws_iam_policy" "argo_rollouts_cloudwatch" {
  name        = "${local.name_prefix}-argo-rollouts-cloudwatch"
  description = "Read-only CloudWatch metrics access for the session-scoped Argo Rollouts controller."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "cloudwatch:GetMetricData"
      Resource = "*"
      Condition = {
        StringEquals = {
          "aws:RequestedRegion" = var.aws_region
        }
      }
    }]
  })

  tags = {
    Name = "${local.name_prefix}-argo-rollouts-cloudwatch"
  }

  depends_on = [terraform_data.approval_gate]
}

resource "aws_iam_role" "argo_rollouts_cloudwatch" {
  # IAM role names are limited to 64 characters; keep this suffix short even
  # when Terraform accepts the maximum session_id length.
  name = "${local.name_prefix}-rollouts-cw"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = "sts:AssumeRoleWithWebIdentity"
      Effect = "Allow"
      Principal = {
        Federated = aws_iam_openid_connect_provider.eks.arn
      }
      Condition = {
        StringEquals = {
          "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:aud" = "sts.amazonaws.com"
          "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:sub" = "system:serviceaccount:argo-rollouts:argo-rollouts"
        }
      }
    }]
  })

  tags = {
    Name = "${local.name_prefix}-rollouts-cw"
  }

  depends_on = [terraform_data.approval_gate]
}

resource "aws_iam_role_policy_attachment" "argo_rollouts_cloudwatch" {
  role       = aws_iam_role.argo_rollouts_cloudwatch.name
  policy_arn = aws_iam_policy.argo_rollouts_cloudwatch.arn
}

resource "aws_wafv2_web_acl" "lab" {
  name  = "${local.name_prefix}-web-acl"
  scope = "REGIONAL"

  default_action {
    allow {}
  }

  rule {
    name     = "custom-header-live-lab-drill"
    priority = 10

    dynamic "action" {
      for_each = var.waf_enforcement_mode == "COUNT" ? [1] : []
      content {
        count {}
      }
    }

    dynamic "action" {
      for_each = var.waf_enforcement_mode == "BLOCK" ? [1] : []
      content {
        block {}
      }
    }

    statement {
      byte_match_statement {
        field_to_match {
          single_header {
            name = "x-live-lab-waf-drill"
          }
        }
        positional_constraint = "EXACTLY"
        search_string         = var.waf_drill_header_value

        text_transformation {
          priority = 0
          type     = "NONE"
        }
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${replace(local.name_prefix, "-", "")}CustomHeaderDrill"
      sampled_requests_enabled   = true
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = "${replace(local.name_prefix, "-", "")}WebAcl"
    sampled_requests_enabled   = true
  }

  depends_on = [terraform_data.approval_gate]
}
