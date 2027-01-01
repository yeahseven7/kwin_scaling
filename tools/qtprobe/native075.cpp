// Renders the same probe content as a native 0.75-DPR raster (480x360), to compare against
// the bilinear-shrunk 1x buffer KWin receives from unpatched Qt.
#include <QGuiApplication>
#include <QImage>
#include <QPainter>
#include <QFont>
#include <QFontMetrics>

int main(int argc, char **argv) {
    QGuiApplication app(argc, argv);
    QImage img(480, 360, QImage::Format_RGB32);
    img.fill(QColor(24, 24, 28));
    QPainter p(&img);
    p.scale(0.75, 0.75);
    QFont f("Noto Sans", 10);
    f.setHintingPreference(QFont::PreferDefaultHinting);
    p.setFont(f);
    p.setPen(Qt::white);
    int y = 40;
    const char *lines[] = {
        "The quick brown fox jumps over the lazy dog",
        "0123456789 ABCDEFGHIJKLMNOPQRSTUVWXYZ abcdef",
        "Hamburgefonstiv — fractional scaling probe",
    };
    for (auto l : lines) { p.drawText(20, y, QString::fromUtf8(l)); y += QFontMetrics(f).height() + 8; }
    p.setPen(QPen(Qt::white, 1));
    for (int i = 0; i < 3; ++i) {
        p.drawLine(20, 150 + i*20, 220, 150 + i*20);
        p.drawLine(250 + i*30, 140, 250 + i*30, 200);
    }
    for (int i = 0; i < 40; ++i) p.drawPoint(20 + i*2, 230);
    p.drawRect(20, 250, 101, 61);
    p.drawRect(150, 250, 100, 60);
    p.end();
    img.save(argv[1]);
    return 0;
}
