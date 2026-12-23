{{/* Common labels */}}
{{- define "taskpod.labels" -}}
app.kubernetes.io/name: taskpod
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end }}

{{/* Pod labels of the egress proxy and Postgres: no chart or app version, so an upgrade restarts
  them only when they change themselves. A restart of the proxy cuts running tasks' connections. */}}
{{- define "taskpod.stablePodLabels" -}}
app.kubernetes.io/name: taskpod
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "taskpod.image" -}}
{{- $img := index . 0 -}}{{- $what := index . 1 -}}{{- $root := index . 2 -}}
{{- if not $img.repository }}{{ fail (printf "image.%s.repository is required" $what) }}{{ end -}}
{{- printf "%s:%s" $img.repository (default $root.Chart.AppVersion $img.tag) -}}
{{- end }}

{{- define "taskpod.gitApiHost" -}}
{{- if .Values.git.apiHost }}{{ .Values.git.apiHost }}{{ else if eq .Values.git.host "github.com" }}api.github.com{{ else }}{{ .Values.git.host }}{{ end -}}
{{- end }}

{{/* Hosts the egress proxy allows: Anthropic, the Git host and its API host, extras. */}}
{{- define "taskpod.allowedHosts" -}}
{{- $hosts := concat .Values.egress.allowedHosts (list .Values.git.host (include "taskpod.gitApiHost" .)) .Values.egress.extraHosts -}}
{{- uniq $hosts | sortAlpha | join "\n" -}}
{{- end }}

{{- define "taskpod.proxyUrl" -}}
{{- printf "http://taskpod-egress-proxy.%s.svc.cluster.local:%d" .Release.Namespace (int .Values.egress.proxy.port) -}}
{{- end }}

{{/* True when templates run against a live cluster (lookup works), not `helm template`. */}}
{{- define "taskpod.live" -}}
{{- if lookup "v1" "Namespace" "" "kube-system" }}true{{ end -}}
{{- end }}

{{/* Generated values that must survive `helm upgrade`: reuse what the Secret already holds. */}}
{{- define "taskpod.generated" -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace "taskpod-generated" -}}
{{- $data := dict -}}
{{- if $existing }}{{ $data = $existing.data }}{{ end -}}
{{- $out := dict -}}
{{- $_ := set $out "master-key" (get $data "master-key" | default (randBytes 32 | b64enc)) -}}
{{- $_ := set $out "session-secret" (get $data "session-secret" | default (randAlphaNum 64 | b64enc)) -}}
{{- $_ := set $out "admin-password" (get $data "admin-password" | default (randAlphaNum 24 | b64enc)) -}}
{{- $_ := set $out "postgres-password" (get $data "postgres-password" | default (randAlphaNum 32 | b64enc)) -}}
{{- toYaml $out -}}
{{- end }}

{{/* The Secret with master-key, session-secret, admin-password, postgres-password and database-url:
  the pre-created secrets.existingSecret, or the generated taskpod-generated. */}}
{{- define "taskpod.secretName" -}}
{{- .Values.secrets.existingSecret | default "taskpod-generated" -}}
{{- end }}

{{/* image.pullSecrets as names; entries may be "name" or {name: name}. */}}
{{- define "taskpod.pullSecretNames" -}}
{{- $names := list -}}
{{- range .Values.image.pullSecrets -}}
{{- if kindIs "map" . }}{{ $names = append $names (required "image.pullSecrets: every entry needs a name" .name) }}{{ else }}{{ $names = append $names (toString .) }}{{ end -}}
{{- end -}}
{{- join "," $names -}}
{{- end }}

{{/* The imagePullSecrets field of a pod spec; empty without image.pullSecrets.
  Use as: with include "taskpod.imagePullSecrets" . -> nindent 6 (see orchestrator.yaml). */}}
{{- define "taskpod.imagePullSecrets" -}}
{{- $names := include "taskpod.pullSecretNames" . -}}
{{- if $names -}}
imagePullSecrets:
{{- range splitList "," $names }}
  - name: {{ . }}
{{- end }}
{{- end -}}
{{- end }}
