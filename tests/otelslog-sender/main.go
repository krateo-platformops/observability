// A sender that uses the OpenTelemetry slog bridge, as a program that logs through it would, and sends the field error_full
// plain and inside a group straight to a collector's OTLP/HTTP port. Test tool only (tests/error-full-docker.py).
package main

import (
	"context"
	"log/slog"
	"os"

	"go.opentelemetry.io/contrib/bridges/otelslog"
	"go.opentelemetry.io/otel/exporters/otlp/otlplog/otlploghttp"
	sdklog "go.opentelemetry.io/otel/sdk/log"
)

func main() {
	ctx := context.Background()
	sample := os.Getenv("SAMPLE")
	exp, err := otlploghttp.New(ctx, otlploghttp.WithEndpoint(os.Getenv("ENDPOINT")), otlploghttp.WithInsecure())
	if err != nil {
		panic(err)
	}
	lp := sdklog.NewLoggerProvider(sdklog.WithProcessor(sdklog.NewSimpleProcessor(exp)))
	l := slog.New(otelslog.NewHandler("sender", otelslog.WithLoggerProvider(lp)))
	l.Info("bridge control", "keep", "yes")
	l.Info("plain", "keep", "yes", "error_full", sample)
	l.Info("in a group", "keep", "yes", slog.Group("error", slog.String("error_full", sample), slog.String("type", "t")))
	l.WithGroup("g").Info("with group", "keep", "yes", "error_full", sample)
	l.WithGroup("g").WithGroup("h").Info("two groups", "keep", "yes", "error_full", sample)
	if err := lp.Shutdown(ctx); err != nil {
		panic(err)
	}
}
