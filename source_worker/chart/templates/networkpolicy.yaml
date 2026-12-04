{{- if .Values.enabled }}
{{- /* An empty peer list would render as "all sources", so each is required here as
in the schema, which a Helm run can skip. */}}
{{- if not .Values.network.callers }}
{{- fail "source worker needs at least one approved caller" }}
{{- end }}
{{- if not .Values.network.dns.nameservers }}
{{- fail "source worker needs at least one DNS nameserver" }}
{{- end }}
{{- if not (or .Values.network.httpsCidrs .Values.network.httpsPods) }}
{{- fail "source worker needs at least one HTTPS egress destination" }}
{{- end }}
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: {{ include "loom-source-worker.name" . }}
  namespace: {{ .Release.Namespace | quote }}
spec:
  podSelector:
    matchLabels:
      {{- include "loom-source-worker.selector" . | nindent 6 }}
  policyTypes: [Ingress, Egress]
  ingress:
    - from:
        {{- range .Values.network.callers }}
        - {{ include "loom-source-worker.podPeer" . | nindent 10 | trim }}
        {{- end }}
      ports:
        - port: 8443
          protocol: TCP
  egress:
    - to:
        {{- range .Values.network.dns.nameservers }}
        - ipBlock:
            cidr: {{ printf "%s/32" (include "loom-source-worker.ipv4Address" .) | quote }}
        {{- end }}
        {{- range .Values.network.dns.pods }}
        - {{ include "loom-source-worker.podPeer" . | nindent 10 | trim }}
        {{- end }}
      ports:
        - port: 53
          protocol: UDP
        - port: 53
          protocol: TCP
    {{- range .Values.network.httpsPods }}
    - to:
        - {{ include "loom-source-worker.podPeer" . | nindent 10 | trim }}
      ports:
        - port: {{ required "source worker HTTPS egress needs a port" .port }}
          protocol: TCP
    {{- end }}
    {{- range .Values.network.httpsCidrs }}
    - to:
        - ipBlock:
            cidr: {{ include "loom-source-worker.ipv4Network" .cidr | quote }}
      ports:
        - port: {{ required "source worker HTTPS egress needs a port" .port }}
          protocol: TCP
    {{- end }}
{{- end }}
