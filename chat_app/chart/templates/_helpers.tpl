{{- define "loom-chat-app.fullname" -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?$" .Release.Name) -}}
{{- fail "chat app release name must be a DNS label" -}}
{{- end -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "loom-chat-app.selector" -}}
app.kubernetes.io/name: loom-chat-app
app.kubernetes.io/instance: {{ .Release.Name | quote }}
{{- end -}}

{{/* Refusals every render runs, here as in values.schema.json, which a Helm run can
skip. No template creates a Secret: the values only name them. */}}
{{- define "loom-chat-app.checked" -}}
{{- if not .Values.image -}}
{{- fail "chat app image is required" -}}
{{- end -}}
{{- if not (regexMatch "@sha256:[a-f0-9]{64}$" .Values.image) -}}
{{- fail "chat app image must be an @sha256: reference" -}}
{{- end -}}
{{- if not .Values.secrets.platform.name -}}
{{- fail "chat app needs secrets.platform.name" -}}
{{- end -}}
{{- if eq (not .Values.secrets.loomKey.name) (not .Values.secrets.loomToken.name) -}}
{{- fail "chat app needs exactly one of secrets.loomKey.name and secrets.loomToken.name" -}}
{{- end -}}
{{- if and (eq .Values.store.mode "postgres") (not .Values.store.dsnSecret.name) -}}
{{- fail "postgres mode needs store.dsnSecret.name" -}}
{{- end -}}
{{- if .Values.delegation.enabled -}}
{{- if not .Values.secrets.loomKey.name -}}
{{- fail "delegation needs secrets.loomKey.name: a code is redeemed with the bot's key" -}}
{{- end -}}
{{- if not .Values.secrets.stateKey.name -}}
{{- fail "delegation needs secrets.stateKey.name" -}}
{{- end -}}
{{- if not .Values.delegation.ingressFrom -}}
{{- fail "delegation needs delegation.ingressFrom" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* The consent callback's port and path, from the app's config and its defaults. */}}
{{- define "loom-chat-app.callbackPort" -}}
{{- (((.Values.config | default dict).delegation | default dict).callback | default dict).port | default 8080 | int -}}
{{- end -}}

{{- define "loom-chat-app.callbackPath" -}}
{{- (((.Values.config | default dict).delegation | default dict).callback | default dict).path | default "/delegation/callback" -}}
{{- end -}}

{{/* The replica count: `replicas`, else 2 with postgres and 1 embedded. One SQLite file
serves one replica, so embedded refuses more. */}}
{{- define "loom-chat-app.replicas" -}}
{{- $mode := .Values.store.mode -}}
{{- if not (has $mode (list "embedded" "postgres")) -}}
{{- fail "store.mode must be embedded or postgres" -}}
{{- end -}}
{{- $n := .Values.replicas -}}
{{- if kindIs "invalid" $n -}}
{{- $n = ternary 1 2 (eq $mode "embedded") -}}
{{- end -}}
{{- $n = int $n -}}
{{- if lt $n 1 -}}
{{- fail "replicas must be at least 1" -}}
{{- end -}}
{{- if and (eq $mode "embedded") (gt $n 1) -}}
{{- fail "the embedded store serves one replica: set store.mode postgres for more" -}}
{{- end -}}
{{- $n -}}
{{- end -}}

{{/* The app's config file: `config`, with the paths of the chart's mounts and the
telemetry export the chart decides. */}}
{{- define "loom-chat-app.config" -}}
{{- $cfg := deepCopy (.Values.config | default dict) -}}
{{- range list "loom.key_file" "loom.token_file" "platform.credential_files" "store.dsn_file" "store.embedded_file" "readiness.status_file" "ui.home_markdown_file" "telemetry.service_name" "telemetry.otlp_endpoint" "delegation.enabled" "delegation.state_key_file" -}}
{{- $parts := splitList "." . -}}
{{- if hasKey (get $cfg (index $parts 0) | default dict) (index $parts 1) -}}
{{- fail (printf "config.%s is set by the chart from its values" .) -}}
{{- end -}}
{{- end -}}
{{- $secrets := "/run/secrets/loom-chat-app" -}}
{{- $loom := get $cfg "loom" | default dict -}}
{{- if .Values.secrets.loomKey.name -}}
{{- $_ := set $loom "key_file" (printf "%s/loom-key.pem" $secrets) -}}
{{- else -}}
{{- $_ := set $loom "token_file" (printf "%s/loom-token" $secrets) -}}
{{- end -}}
{{- $platform := get $cfg "platform" | default dict -}}
{{- $files := dict -}}
{{- range $name, $_ := .Values.secrets.platform.keys -}}
{{- $_ := set $files $name (printf "%s/platform-%s" $secrets $name) -}}
{{- end -}}
{{- $_ := set $platform "credential_files" $files -}}
{{- $store := get $cfg "store" | default dict -}}
{{- if eq .Values.store.mode "postgres" -}}
{{- $_ := set $store "dsn_file" (printf "%s/store-dsn" $secrets) -}}
{{- else -}}
{{- $_ := set $store "embedded_file" "/var/lib/chat-app/turns.db" -}}
{{- end -}}
{{- $readiness := get $cfg "readiness" | default dict -}}
{{- $_ := set $readiness "status_file" "/run/chat-app/ready.json" -}}
{{- $telemetry := get $cfg "telemetry" | default dict -}}
{{- $_ := set $telemetry "service_name" (include "loom-chat-app.fullname" .) -}}
{{- $_ := set $telemetry "otlp_endpoint" .Values.telemetry.otlpEndpoint -}}
{{- range $section, $value := dict "loom" $loom "platform" $platform "store" $store "readiness" $readiness "telemetry" $telemetry -}}
{{- $_ := set $cfg $section $value -}}
{{- end -}}
{{- /* Without a welcome file the section stays the values' own, as delegation's does. */ -}}
{{- if .Values.homeMarkdown -}}
{{- $ui := get $cfg "ui" | default dict -}}
{{- $_ := set $ui "home_markdown_file" "/etc/loom-chat-app/home.md" -}}
{{- $_ := set $cfg "ui" $ui -}}
{{- end -}}
{{- /* With delegation off the section stays the values' own, so the config is one a
build without delegation also loads during a rolling update. */ -}}
{{- if .Values.delegation.enabled -}}
{{- $delegation := get $cfg "delegation" | default dict -}}
{{- $_ := set $delegation "enabled" true -}}
{{- $_ := set $delegation "state_key_file" (printf "%s/delegation-state-key" $secrets) -}}
{{- $_ := set $cfg "delegation" $delegation -}}
{{- end -}}
{{- toYaml $cfg -}}
{{- end -}}

{{- define "loom-chat-app.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: [ALL]
{{- end -}}

{{- define "loom-chat-app.podPeer" -}}
{{- /* An empty selector would select every Pod in the namespace. */}}
{{- if not .matchLabels }}
{{- fail "chat app peer needs nonempty matchLabels" }}
{{- end }}
namespaceSelector:
  matchLabels:
    kubernetes.io/metadata.name: {{ .namespace | quote }}
podSelector:
  matchLabels:
    {{- range $label, $value := .matchLabels }}
    {{ $label | quote }}: {{ $value | quote }}
    {{- end }}
{{- end -}}

{{- define "loom-chat-app.ipv4Network" -}}
{{- $parts := splitList "/" . -}}
{{- if or (ne (len $parts) 2) (not (regexMatch "^([1-9]|[12][0-9]|3[0-2])$" (index $parts 1))) -}}
{{- fail "chat app egress CIDR must be an IPv4 network with a 1-32 prefix" -}}
{{- end -}}
{{- $_ := include "loom-chat-app.ipv4Address" (index $parts 0) -}}
{{- $address := 0 -}}
{{- range (splitList "." (index $parts 0)) -}}
{{- $address = add (mul $address 256) (int .) -}}
{{- end -}}
{{- $hostBlock := 1 -}}
{{- range (until (int (sub 32 (int (index $parts 1))))) -}}
{{- $hostBlock = mul $hostBlock 2 -}}
{{- end -}}
{{- if ne (mod $address $hostBlock) 0 -}}
{{- fail "chat app egress CIDR has host bits set" -}}
{{- end -}}
{{- . -}}
{{- end -}}

{{/* An IPv4 address, refused here as well as in the schema so a Helm that skips the
schema's ipv4 format still cannot render an IPv6 rule. */}}
{{- define "loom-chat-app.ipv4Address" -}}
{{- if not (regexMatch "^((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])\\.){3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])$" .) -}}
{{- fail "chat app DNS nameserver or egress CIDR must be an IPv4 address" -}}
{{- end -}}
{{- . -}}
{{- end -}}
