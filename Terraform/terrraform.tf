terraform {
  # Same version as CI (setup-terraform in deploy.yml/testing.yml). The state is
  # in git, so a manual apply with another version rewrites its format: keep
  # your local Terraform on this version too.
  required_version = ">= 1.17.2, < 2.0.0"

  required_providers {
    proxmox = {
      source  = "bpg/proxmox"
      version = "~> 0.70.1"
    }
  }
}