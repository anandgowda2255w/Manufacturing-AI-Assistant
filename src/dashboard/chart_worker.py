"""Draw one chart as a PNG in a process of its own: python chart_worker.py OUT.png < figure.json

Started by dashboard/reports.py, which ends this process and everything it started when drawing takes too long.
"""
import sys


def main() -> None:
    import plotly.io as pio
    figure = pio.from_json(sys.stdin.buffer.read().decode("utf-8"))
    try:
        image = pio.to_image(figure, format="png", width=1000, height=560, scale=2)
    finally:
        pio.kaleido.scope._shutdown_kaleido()       # its helper would otherwise outlive this process
    with open(sys.argv[1], "wb") as out:
        out.write(image)


if __name__ == "__main__":
    main()
