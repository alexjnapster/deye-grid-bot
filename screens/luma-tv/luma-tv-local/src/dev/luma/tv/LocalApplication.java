package dev.luma.tv.local;

public final class LocalApplication extends android.app.Application {
    @Override public void onCreate() {
        super.onCreate();
        L10n.init(this);
    }
}
