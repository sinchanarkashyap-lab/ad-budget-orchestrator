import argparse
from pipeline import run_pipeline

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default="dataset/marketing_requests.csv")
    parser.add_argument("--output", default="output.csv")
    parser.add_argument("--dataset-dir", default="dataset")
    args = parser.parse_args()
    run_pipeline(args.input, args.output, args.dataset_dir)

if __name__ == "__main__":
    main()