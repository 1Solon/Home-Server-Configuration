---
machine:
  install:
    disk: {{ .Node.Data.installDisk }}
  kubelet:
    extraArgs:
      image-gc-high-threshold: "68"
      image-gc-low-threshold: "60"
    extraConfig:
      shutdownGracePeriod: 120s
      shutdownGracePeriodCriticalPods: 60s
  files:
    - path: /etc/cri/conf.d/20-customization.part
      op: create
      content: |-
        [plugins."io.containerd.cri.v1.images"]
          discard_unpacked_layers = false
    - op: overwrite
      path: /etc/nfsmount.conf
      permissions: 0o644
      content: |-
        [ NFSMount_Global_Options ]
        nfsvers=4.2
        hard=True
        nconnect=16
        noatime=True
  features:
    hostDNS:
      enabled: true
      resolveMemberNames: true
  kernel:
    modules:
{{- if eq .Node.Host "kube5" }}
      - name: nvidia
      - name: nvidia_uvm
      - name: nvidia_drm
      - name: nvidia_modeset
{{- end }}
      - name: dm_thin_pool
      - name: drbd
        parameters:
          - usermode_helper=disabled
      - name: drbd_transport_tcp
      - name: nvme_tcp
      - name: vfio_pci
      - name: uio_pci_generic
  sysctls:
    vm.nr_hugepages: 0
