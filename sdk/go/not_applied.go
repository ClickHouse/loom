package loom

import (
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"strings"
)

// CodeNotApplied is the Code of the Error a call returns when a 2xx answer shows the
// server did not apply a field the request sent: it does not know the field, as an older
// build during a rolling upgrade does not. Fields names them and Stored tells whether a
// write was stored without them; the Error is retryable only when nothing was stored.
const CodeNotApplied = "NOT_APPLIED"

const (
	// audienceField is the field a reply echoes with the audience it was read for. An
	// operation whose row names it also counts a non-blank audienceHeader as an audience
	// sent.
	audienceField  = "audience"
	audienceHeader = "X-Loom-Audience"
	// eachEntry is how a row writes a field of each item of the request's entries.
	eachEntry = "entries[]."
)

// appliedField is one request field an operation checks was applied, and the answer
// field only a server that applied it sends ("": ignored_args alone tells).
type appliedField struct{ name, proof string }

// sentField reports whether the request sent field: a top-level field not null,
// entries[].f when some entry carries f not null, and audience also when the request
// carried the audience header.
func sentField(payload map[string]any, field string, audience bool) bool {
	name, each := strings.CutPrefix(field, eachEntry)
	if !each {
		return payload[field] != nil || field == audienceField && audience
	}
	entries, _ := payload["entries"].([]any)
	return slices.ContainsFunc(entries, func(entry any) bool {
		item, ok := entry.(map[string]any)
		return ok && item[name] != nil
	})
}

// missingFields returns the fields of checked that payload sent and answer shows were not
// applied, in checked's order, each with its entries[]. prefix: ignored_args names it (the
// bare name of entries[].f), or its proof is absent or null. A JSON null decodes to nil.
func missingFields(checked []appliedField, payload, answer map[string]any, audience bool) []string {
	ignored, _ := answer["ignored_args"].([]any)
	var missing []string
	for _, field := range checked {
		if !sentField(payload, field.name, audience) {
			continue
		}
		bare := strings.TrimPrefix(field.name, eachEntry)
		if slices.Contains(ignored, any(bare)) || field.proof != "" && answer[field.proof] == nil {
			missing = append(missing, field.name)
		}
	}
	return missing
}

// notAppliedMessage is the message every Loom SDK prints for an answer of op that did not
// apply fields. A stored write is never told to be sent again.
func notAppliedMessage(op string, fields []string, stored bool) string {
	done, pronoun := "answered", "them"
	if stored {
		done = "stored the write"
	}
	if len(fields) == 1 {
		pronoun = "it"
	}
	return fmt.Sprintf("%s: this server does not support %s; it %s without %s", op, strings.Join(fields, ", "), done, pronoun)
}

// audienceSent reports whether header carries a non-blank X-Loom-Audience, named in any case.
func audienceSent(header http.Header) bool {
	for name, values := range header {
		if strings.EqualFold(name, audienceHeader) && slices.ContainsFunc(values, func(v string) bool {
			return strings.TrimSpace(v) != ""
		}) {
			return true
		}
	}
	return false
}

// notApplied returns the Error for a 2xx answer of op that shows a field of its row in
// appliedFieldOperations, sent in payload with header, was not applied; nil for an
// operation with no row, a request that sent none of its fields, and a body that is not a
// JSON object. It decodes the raw answer, which a typed output may not hold all of.
// Stored is true unless the operation is read-only.
func notApplied(op string, payload, answer []byte, header http.Header) *Error {
	checked, ok := appliedFieldOperations[op]
	if !ok {
		return nil
	}
	var request map[string]any
	if json.Unmarshal(payload, &request) != nil {
		return nil
	}
	audience := audienceSent(header)
	if !slices.ContainsFunc(checked, func(field appliedField) bool { return sentField(request, field.name, audience) }) {
		return nil
	}
	var decoded map[string]any
	if json.Unmarshal(answer, &decoded) != nil {
		return nil
	}
	missing := missingFields(checked, request, decoded, audience)
	if len(missing) == 0 {
		return nil
	}
	fields := make([]string, len(missing))
	for i, field := range missing {
		fields[i] = strings.TrimPrefix(field, eachEntry)
	}
	stored := !operationPolicies[op].readOnly
	return &Error{
		Op: op, Status: http.StatusOK, Code: CodeNotApplied, Message: notAppliedMessage(op, fields, stored),
		Category: CategoryDependency, Retryable: !stored, Fields: fields, Stored: stored,
	}
}
