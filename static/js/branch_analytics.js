document.addEventListener('DOMContentLoaded', function () {
    if (typeof Chart === 'undefined') {
        return;
    }

    document.querySelectorAll('[id^="branchTargetTrend-"]').forEach(function (canvas) {
        if (canvas.tagName !== 'CANVAS') {
            return;
        }
        var dataElement = document.getElementById(canvas.id.replace('branchTargetTrend-', 'branchTargetTrendData-'));
        if (!dataElement) {
            return;
        }
        var chartData;
        try {
            chartData = JSON.parse(dataElement.textContent);
        } catch (error) {
            return;
        }
        new Chart(canvas, {
            type: 'line',
            data: {
                labels: chartData.labels,
                datasets: [
                    {label: 'Фактическая накопленная выручка', data: chartData.actual, borderColor: '#176b45', backgroundColor: 'rgba(23, 107, 69, 0.12)', fill: true, tension: 0.25, spanGaps: false},
                    {label: 'Плановая накопленная выручка', data: chartData.planned, borderColor: '#3454d1', borderDash: [6, 4], pointRadius: 1, tension: 0}
                ]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                interaction: {intersect: false, mode: 'index'},
                plugins: {tooltip: {callbacks: {label: function (context) { return context.dataset.label + ': ' + context.parsed.y.toLocaleString('ru-RU', {minimumFractionDigits: 2, maximumFractionDigits: 2}) + ' сом'; }}}},
                scales: {y: {beginAtZero: true, ticks: {callback: function (value) { return value.toLocaleString('ru-RU') + ' сом'; }}}}
            }
        });
    });
});
