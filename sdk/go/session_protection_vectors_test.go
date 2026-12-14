package loom

import (
	"bytes"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"strings"
	"testing"
)

type protectionVectors struct {
	Description string             `json:"description"`
	Vectors     []protectionVector `json:"vectors"`
}

type protectionVector struct {
	Name     string           `json:"name"`
	Envelope json.RawMessage  `json:"envelope"`
	Expect   string           `json:"expect"`
	Fill     []protectionFill `json:"fill"`
}

type protectionFill struct {
	Key        string          `json:"key"`
	Count      int             `json:"count"`
	Value      json.RawMessage `json:"value"`
	TextRepeat *struct {
		Unit  string `json:"unit"`
		Count int    `json:"count"`
	} `json:"text_repeat"`
}

// envelope decodes the vector's envelope as observe decodes an answer and applies each
// fill in order. Every element of a filled array is decoded on its own.
func (v protectionVector) envelope(t *testing.T) map[string]any {
	t.Helper()
	decoded, err := decodeJSON(v.Envelope)
	if err != nil {
		t.Fatalf("envelope: %v", err)
	}
	envelope, object := decoded.(map[string]any)
	if !object {
		t.Fatalf("envelope is not an object: %s", v.Envelope)
	}
	for _, fill := range v.Fill {
		if _, present := envelope[fill.Key]; !present {
			t.Fatalf("fill names %q, which the envelope lacks", fill.Key)
		}
		filled := make([]any, fill.Count)
		for i := range filled {
			value, err := decodeJSON(fill.Value)
			if err != nil {
				t.Fatalf("fill value: %v", err)
			}
			fields, object := value.(map[string]any)
			if !object {
				t.Fatalf("fill value is not an object: %s", fill.Value)
			}
			if fill.TextRepeat != nil {
				fields["text"] = strings.Repeat(fill.TextRepeat.Unit, fill.TextRepeat.Count)
			}
			filled[i] = fields
		}
		envelope[fill.Key] = filled
	}
	return envelope
}

// TestSessionProtectionVectors runs the walk over the vectors every Loom client shares.
func TestSessionProtectionVectors(t *testing.T) {
	raw, err := os.ReadFile("../testdata/session_protection_vectors.json")
	if errors.Is(err, fs.ErrNotExist) {
		t.Skip("the session protection vectors live in the Loom repository, outside this module")
	}
	if err != nil {
		t.Fatal(err)
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	var file protectionVectors
	if err := decoder.Decode(&file); err != nil {
		t.Fatalf("the vector file: %v", err)
	}
	if len(file.Vectors) == 0 {
		t.Fatal("the vector file holds no vector")
	}
	names := map[string]bool{}
	for _, vector := range file.Vectors {
		if vector.Name == "" || names[vector.Name] {
			t.Fatalf("vector name %q is empty or repeated", vector.Name)
		}
		names[vector.Name] = true
		t.Run(vector.Name, func(t *testing.T) {
			marked, err := markedEnvelope(vector.envelope(t))
			got := "clean"
			switch {
			case err != nil:
				got = "refused"
				if !errors.Is(err, ErrSessionProtectionUnavailable) {
					t.Errorf("the walk failed with %v, want ErrSessionProtectionUnavailable", err)
				}
			case marked:
				got = "mirrored"
			}
			if got != vector.Expect {
				t.Errorf("walk = %s, want %s", got, vector.Expect)
			}
		})
	}
}
