variable "name" {
  type = string
}

variable "vmid" {
  type = number
}

variable "ciuser" {
  type = string
}

variable "cipassword" {
  type = string
}

variable "ip" {
  type        = string
  description = "Static IP for the VM"
}


variable "cores" {
  type = number
}

variable "memory" {
  type = number
}

variable "balloon" {
  type        = number
  default     = 0
  description = "Minimum balloon memory in MB (0 = ballooning disabled). Proxmox reclaims memory between this value and 'memory' when the host is under pressure."
}

# VM ID of the cloud-init template to clone (ubuntu-24.04-cloud-init-template).
variable "clone_vm_id" {
  type = number
}

variable "full_clone" {
  type    = bool
  default = false
}

variable "target_node" {
  type = string
}


variable "disks" {
  type = list(object({
    datastore_id = string # e.g., "local-lvm"
    interface    = string # e.g., "virtio0" or "scsi0"
    size         = number # in GB
    file_format  = string # e.g., "qcow2"
    file_id      = string # empty string if creating new
    iothread     = bool   # true/false
    discard      = string # "on" or "off"
  }))
  default = []
}


variable "cloudinit_storage" {
  type    = string
  default = "local-lvm"
}

variable "cloudinit_size" {
  type    = string
  default = "5G"
}

variable "ssh_key_path" {
  type        = string
  default     = "/home/ubuntu/.ssh/id_rsa.pub"
  description = "Path to the SSH public key for cloud-init access"
}
variable "startup_order" {
  type        = number
  default     = null
  description = "Proxmox startup order (lower boots first, shutdown is reversed). null = unordered."
}

variable "startup_delay" {
  type        = number
  default     = 0
  description = "Seconds Proxmox waits after starting this VM before starting the next one."
}

variable "hostpcis" {
  type    = list(string)
  default = []
}

variable "ssh_public_key" {
  description = "Public SSH key for VM access"
  type        = string
}