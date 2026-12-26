from train import run_training


def main():
    run_training(
        variant="flash",
        mode="synthetic",
        epochs=80,
        batch_size=4,
        grad_accum=4,
        lr=3e-4,
        samples_per_epoch=800,
        val_samples=48,
    )


if __name__ == "__main__":
    main()
