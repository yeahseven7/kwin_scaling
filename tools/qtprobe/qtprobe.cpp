#include <QApplication>
#include <QWidget>
#include <QPainter>
#include <QScreen>
#include <QTimer>
#include <QImage>
#include <QFont>
#include <QFontMetrics>
#include <QJsonDocument>
#include <QJsonObject>
#include <cstdio>

static void emitProbeJson(const QWidget &w, const QSize &grab)
{
    QScreen *s = QGuiApplication::primaryScreen();
    QJsonObject o;
    o["qt_version"] = QString::fromLatin1(qVersion());
    o["platform"] = QGuiApplication::platformName();
    if (s) {
        o["screen"] = s->name();
        o["screen_geometry"] = QStringLiteral("%1x%2").arg(s->geometry().width()).arg(s->geometry().height());
        o["screen_dpr"] = s->devicePixelRatio();
        o["logical_dpi"] = s->logicalDotsPerInch();
        o["physical_dpi"] = s->physicalDotsPerInch();
    }
    o["window_logical"] = QStringLiteral("%1x%2").arg(w.width()).arg(w.height());
    o["window_dpr"] = w.devicePixelRatio();
    if (!grab.isEmpty()) {
        o["grab"] = QStringLiteral("%1x%2").arg(grab.width()).arg(grab.height());
    }
    const QByteArray line = QJsonDocument(o).toJson(QJsonDocument::Compact);
    std::printf("QTPROBE_JSON %s\n", line.constData());
    std::fflush(stdout);
}

class Probe : public QWidget {
public:
    Probe(const QString &outPrefix, int seconds) : m_prefix(outPrefix) {
        setWindowTitle("qtprobe");
        resize(640, 480);
        m_font = QFont("Noto Sans", 10);
        m_font.setHintingPreference(QFont::PreferDefaultHinting);
        if (seconds > 0) {
            QTimer::singleShot(seconds * 1000, this, [this]() {
                QImage img = grab().toImage();
                img.setDevicePixelRatio(1.0);
                img.save(m_prefix + "-grab.png");
                qInfo("grab size=%dx%d dpr=%f", img.width(), img.height(), devicePixelRatio());
                emitProbeJson(*this, img.size());
                close();
            });
        }
    }
protected:
    void paintEvent(QPaintEvent *) override {
        QPainter p(this);
        p.fillRect(rect(), QColor(24, 24, 28));
        p.setFont(m_font);
        p.setPen(Qt::white);
        int y = 40;
        const char *lines[] = {
            "The quick brown fox jumps over the lazy dog",
            "0123456789 ABCDEFGHIJKLMNOPQRSTUVWXYZ abcdef",
            "Hamburgefonstiv — fractional scaling probe",
        };
        for (auto l : lines) {
            p.drawText(20, y, QString::fromUtf8(l));
            y += QFontMetrics(m_font).height() + 8;
        }
        // 1-px hairlines and a 1px checker column
        for (int i = 0; i < 3; ++i) {
            p.setPen(QPen(Qt::white, 1));
            p.drawLine(20, 150 + i*20, 220, 150 + i*20);
            p.drawLine(250 + i*30, 140, 250 + i*30, 200);
        }
        p.setPen(QPen(Qt::white, 1));
        for (int i = 0; i < 40; ++i)
            p.drawPoint(20 + i*2, 230);
        p.drawRect(20, 250, 101, 61);
        p.drawRect(150, 250, 100, 60);
    }
private:
    QString m_prefix;
    QFont m_font;
};

int main(int argc, char **argv) {
    QApplication app(argc, argv);
    QString prefix = (argc > 1) ? QString::fromLocal8Bit(argv[1]) : QString("probe");
    int secs = (argc > 2) ? QString::fromLocal8Bit(argv[2]).toInt() : 0;
    QScreen *s = QGuiApplication::primaryScreen();
    qInfo("screen geometry=%dx%d dpr=%f logicalDpi=%f physicalDpi=%f",
          s->geometry().width(), s->geometry().height(), s->devicePixelRatio(),
          s->logicalDotsPerInch(), s->physicalDotsPerInch());
    Probe w(prefix, secs);
    w.show();
    qInfo("window logical=%dx%d", w.width(), w.height());
    emitProbeJson(w, QSize());
    if (secs == 0) return 0;
    return app.exec();
}
