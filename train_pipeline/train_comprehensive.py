from train import run_training


def main():
    run_training(
        variant="pro",
        mode="mixed",
        epochs=100,
        batch_size=4,
        grad_accum=4,
        lr=3e-4,
        samples_per_epoch=1000,
        val_samples=48,
        export_onnx_on_finish=True,
    )


if __name__ == "__main__":
    main()
