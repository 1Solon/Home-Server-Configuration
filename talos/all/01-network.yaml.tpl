---
apiVersion: v1alpha1
kind: ResolverConfig
nameservers:
  - address: {{ .Data.nameserver }}
searchDomains:
  disableDefault: false
---
apiVersion: v1alpha1
kind: LinkConfig
name: {{ .Node.Data.networkInterface }}
addresses:
  - address: {{ .Node.IP }}/24
routes:
  - gateway: {{ .Data.gateway }}
{{- if eq .Node.Data.networkInterface "end0" }}
---
# The Turing RK1 network card (RK3588 rk_gmac-dwmac) can stall its transmit
# queue and enter a reset loop under heavy DRBD traffic unless TX offloads are
# turned off and the ring buffers are raised.
apiVersion: v1alpha1
kind: EthernetConfig
name: end0
features:
  tx-tcp-segmentation: false
  tx-tcp6-segmentation: false
  tx-generic-segmentation: false
  tx-udp-segmentation: false
  tx-checksum-ipv4: false
  tx-checksum-ipv6: false
rings:
  rx: 1024
  tx: 1024
{{- end }}
