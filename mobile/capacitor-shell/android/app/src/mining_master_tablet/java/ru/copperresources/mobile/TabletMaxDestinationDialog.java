package ru.copperresources.mobile;

import android.app.Activity;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.Toast;
import androidx.appcompat.app.AlertDialog;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/** Opened from the service PIN menu. Choosing a chat never sends a message. */
final class TabletMaxDestinationDialog {
    private static final String TITLE = "Получатель в MAX";

    static void show(Activity activity, TabletMaxBackground transport) {
        AlertDialog loading = new AlertDialog.Builder(activity).setTitle(TITLE)
            .setMessage("Загружаем группы и диалоги служебного MAX…")
            .setNegativeButton("Закрыть", null).create();
        showSecure(loading);
        transport.loadDestinations(new TabletMaxBackground.Result<TabletMaxBackground.DestinationChoices>() {
            @Override public void done(TabletMaxBackground.DestinationChoices choices) {
                if (!visible(activity, loading)) return;
                if (choices.options().isEmpty()) {
                    loading.setMessage("В служебном MAX пока нет доступных групп или диалогов.");
                    return;
                }
                loading.dismiss();
                showChoices(activity, transport, choices);
            }
            @Override public void failed(String message) {
                if (visible(activity, loading)) loading.setMessage(message);
            }
        });
    }

    private static void showChoices(Activity activity, TabletMaxBackground transport,
                                    TabletMaxBackground.DestinationChoices choices) {
        List<TabletMaxDestination> options = choices.options();
        String[] labels = labels(options);
        int selected = -1;
        for (int i = 0; i < options.size(); i++) {
            if (options.get(i).sameRoute(choices.current())) { selected = i; break; }
        }
        int[] pending = {selected};

        AlertDialog picker = new AlertDialog.Builder(activity).setTitle(TITLE)
            .setSingleChoiceItems(labels, selected, (dialog, index) -> {
                pending[0] = index;
                ((AlertDialog) dialog).getButton(AlertDialog.BUTTON_POSITIVE)
                    .setEnabled(!options.get(index).sameRoute(choices.current()));
            })
            .setPositiveButton("Сохранить", null)
            .setNegativeButton("Закрыть", null).create();
        showSecure(picker);
        Button save = picker.getButton(AlertDialog.BUTTON_POSITIVE);
        save.setEnabled(false);
        save.setOnClickListener(view -> {
            if (pending[0] < 0) return;
            TabletMaxDestination destination = options.get(pending[0]);
            setSaving(picker, true);
            transport.saveDestination(choices.owner(), destination, new TabletMaxBackground.Result<TabletMaxDestination>() {
                @Override public void done(TabletMaxDestination saved) {
                    if (!visible(activity, picker)) return;
                    picker.dismiss();
                    Toast.makeText(activity, "Получатель MAX сохранён. " + saved.label(), Toast.LENGTH_LONG).show();
                }
                @Override public void failed(String message) {
                    if (!visible(activity, picker)) return;
                    setSaving(picker, false);
                    Toast.makeText(activity, message, Toast.LENGTH_LONG).show();
                }
            });
        });
    }

    static String[] labels(List<TabletMaxDestination> options) {
        Map<String, Integer> counts = new HashMap<>();
        for (TabletMaxDestination destination : options) {
            counts.merge(destination.label().toLowerCase(Locale.ROOT), 1, Integer::sum);
        }
        String[] labels = new String[options.size()];
        for (int i = 0; i < labels.length; i++) {
            TabletMaxDestination destination = options.get(i);
            String label = destination.label();
            labels[i] = counts.get(label.toLowerCase(Locale.ROOT)) > 1 ? label + " · №" + destination.chat() : label;
        }
        return labels;
    }

    private static void setSaving(AlertDialog picker, boolean saving) {
        picker.setCancelable(!saving);
        picker.getListView().setEnabled(!saving);
        picker.getButton(AlertDialog.BUTTON_POSITIVE).setEnabled(!saving);
        picker.getButton(AlertDialog.BUTTON_NEGATIVE).setEnabled(!saving);
    }

    private static void showSecure(AlertDialog dialog) {
        if (dialog.getWindow() != null) dialog.getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        dialog.show();
    }

    private static boolean visible(Activity activity, AlertDialog dialog) {
        return !activity.isFinishing() && !activity.isDestroyed() && dialog.isShowing();
    }

    private TabletMaxDestinationDialog() {}
}
