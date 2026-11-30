package loom

import (
	"context"
	"fmt"
	"strings"

	"github.com/ClickHouse/loom/sdk/go/wire"
)

func requireNamedNamespace(op, namespace string) error {
	switch strings.TrimSpace(namespace) {
	case "", "-", "*":
		return fmt.Errorf("%s: namespace must be named explicitly", op)
	}
	return nil
}

func requirePolicyNamespace(op, scope string, namespace *string) error {
	if scope != "namespace" {
		return nil
	}
	if namespace == nil {
		return requireNamedNamespace(op, "")
	}
	return requireNamedNamespace(op, *namespace)
}

// Option sets fields on an operation's input. Options apply in order.
type Option[T any] func(*T)

// WithInput starts from a typed input. It replaces fields set by earlier options.
// A positional argument takes precedence unless the method treats it as omitted.
func WithInput[T any](input T) Option[T] {
	return func(dst *T) { *dst = input }
}

// Ptr marks an optional non-nullable field as present, even when value is zero.
func Ptr[T any](value T) *T { return &value }

// Some marks an optional nullable field as present with a value.
func Some[T any](value T) wire.Optional[T] { return wire.Some(value) }

// Null marks an optional nullable field as explicitly null.
func Null[T any]() wire.Optional[T] { return wire.Null[T]() }

func applyOptions[T any](opts []Option[T]) T {
	var input T
	for _, opt := range opts {
		if opt != nil {
			opt(&input)
		}
	}
	return input
}

func callOperation[T any](client *clientTransport, ctx context.Context, op string, in any) (*T, error) {
	var out T
	if err := client.call(ctx, op, in, &out); err != nil {
		return nil, err
	}
	return &out, nil
}
