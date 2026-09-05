import SwiftUI
import Charts

/// Daily portfolio value over the selected window, with the window's starting
/// value as a dashed baseline and a scrubbable crosshair.
struct PerformanceChartView: View {
    let report: PerformanceReport
    @State private var selectedDay: Date?

    private var points: [SeriesPoint] { report.series }
    private var tint: Color { report.totalGain >= 0 ? .green : .red }

    var body: some View {
        Chart {
            ForEach(points) { p in
                AreaMark(
                    x: .value("Day", p.day),
                    yStart: .value("Start", report.startValue),
                    yEnd: .value("Value", p.value)
                )
                .foregroundStyle(tint.opacity(0.12))
                .interpolationMethod(.monotone)
                LineMark(x: .value("Day", p.day), y: .value("Value", p.value))
                    .foregroundStyle(tint)
                    .interpolationMethod(.monotone)
            }
            RuleMark(y: .value("Start", report.startValue))
                .foregroundStyle(.secondary.opacity(0.4))
                .lineStyle(StrokeStyle(lineWidth: 1, dash: [4, 4]))
            if let selectedDay, let p = nearest(selectedDay) {
                RuleMark(x: .value("Selected", p.day))
                    .foregroundStyle(.secondary.opacity(0.6))
                    .annotation(position: .top, alignment: .leading) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(p.date).font(.caption2).foregroundStyle(.secondary)
                            Text(Fmt.money(p.value)).font(.caption.monospacedDigit())
                        }
                        .padding(6)
                        .background(.thinMaterial, in: RoundedRectangle(cornerRadius: 6))
                    }
                PointMark(x: .value("Day", p.day), y: .value("Value", p.value))
                    .foregroundStyle(tint)
            }
        }
        .chartXSelection(value: $selectedDay)
        .chartYScale(domain: .automatic(includesZero: false))
        .chartYAxis {
            AxisMarks(position: .trailing) { value in
                AxisGridLine()
                AxisValueLabel {
                    if let v = value.as(Double.self) {
                        Text(Fmt.compactMoney(v)).font(.caption2)
                    }
                }
            }
        }
        .chartXAxis {
            AxisMarks(values: .automatic(desiredCount: 4)) { _ in
                AxisValueLabel(format: .dateTime.month(.abbreviated).day())
                    .font(.caption2)
            }
        }
        .frame(height: 220)
        .overlay {
            if points.isEmpty {
                Text("No data in this window").font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private func nearest(_ d: Date) -> SeriesPoint? {
        points.min { abs($0.day.timeIntervalSince(d)) < abs($1.day.timeIntervalSince(d)) }
    }
}
