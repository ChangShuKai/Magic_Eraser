from train import run_training


def main():
    run_training(
        variant="pro",
        mode="real",
        epochs=30,
        batch_size=4,
        grad_accum=4,
        lr=1e-4,
        samples_per_epoch=400,
        val_samples=32,
        resume=True,
    )


if __name__ == "__main__":
    main()
