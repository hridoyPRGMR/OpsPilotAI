// Each test class starts the whole gateway, which configures Serilog once per process: run them one at a time.
[assembly: Xunit.CollectionBehavior(DisableTestParallelization = true)]
