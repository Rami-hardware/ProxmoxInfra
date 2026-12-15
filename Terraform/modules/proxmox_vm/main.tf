resource "proxmox_virtual_environment_vm" "vm" {
  name      = var.name
  node_name = var.target_node
  vm_id     = var.vmid
  # Managed (not ignore_changes): after a host reboot the guests must come back
  # by themselves, in dependency order — DNS, then the k3s control plane, then
  # the agents — instead of all at once.
  on_boot = true

  dynamic "startup" {
    for_each = var.startup_order == null ? [] : [var.startup_order]
    content {
      order    = startup.value
      up_delay = var.startup_delay
    }
  }
  clone {
    vm_id     = var.clone_vm_id
    node_name = var.target_node # node where the template lives
    full      = var.full_clone
  }

  cpu {
    cores = var.cores
    type  = "host"
  }

  memory {
    dedicated = var.memory
    floating  = var.balloon # enables ballooning; Proxmox shrinks VM RAM down to this when host is under pressure
  }

  dynamic "disk" {
    for_each = var.disks
    content {
      datastore_id = disk.value.datastore_id
      interface    = disk.value.interface
      size         = disk.value.size
      file_format  = lookup(disk.value, "file_format", null)
      file_id      = lookup(disk.value, "file_id", null)
      iothread     = lookup(disk.value, "iothread", null)
      discard      = lookup(disk.value, "discard", null)
    }
  }

  initialization {
    ip_config {
      ipv4 {
        address = var.ip
        gateway = "192.168.10.1"
      }
    }
    user_account {
      keys     = split("\n", trimspace(var.ssh_public_key)) # one key per line (owner, CI)
      username = var.ciuser
      password = var.cipassword
    }
  }

  dynamic "hostpci" {
    for_each = var.hostpcis
    content {
      device = hostpci.value
    }
  }
  network_device {
    bridge = "vmbr0"
  }
  lifecycle {
    # The VMs hold data (media library config, Prometheus/Loki, the k3s
    # datastore). A destroy must be a deliberate code change, not a plan
    # someone missed. Disk size is in ignore_changes too: growing a disk in
    # tfvars does nothing — resize it in Proxmox (qm resize) and update tfvars.
    prevent_destroy = true
    ignore_changes = [
      disk,
      initialization,
      clone,
      hostpci,
      cpu,
      migrate,
      reboot,
      stop_on_destroy,
      timeout_clone,
      timeout_create,
      timeout_migrate,
      timeout_move_disk,
      timeout_reboot,
      timeout_shutdown_vm,
      timeout_start_vm,
      timeout_stop_vm,
      agent,
      operating_system,
    ]
  }

}
