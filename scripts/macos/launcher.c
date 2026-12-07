/* Dock launcher for RESONANCE.

   The Mach-O executable lives inside RESONANCE.app, so macOS keeps this
   bundle's name and icon in the Dock. It then runs the project's main.py
   with the .venv packages. Child processes (video decode) still spawn the
   real .venv interpreter, because bootstrap.py points sys.executable at it.
*/

#include <Python.h>

#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#include <mach-o/dyld.h>

static void trim_inplace(char *s) {
    char *start = s;
    while (*start == ' ' || *start == '\t') {
        start++;
    }
    if (start != s) {
        memmove(s, start, strlen(start) + 1);
    }
    size_t n = strlen(s);
    while (n > 0 && (s[n - 1] == ' ' || s[n - 1] == '\t' ||
                     s[n - 1] == '\n' || s[n - 1] == '\r')) {
        s[--n] = '\0';
    }
}

static int read_cfg_value(const char *path, const char *key, char *out, size_t outlen) {
    FILE *f = fopen(path, "r");
    if (!f) {
        return -1;
    }
    char line[PATH_MAX];
    size_t keylen = strlen(key);
    int found = -1;
    while (fgets(line, sizeof(line), f)) {
        char *sep = strchr(line, '=');
        if (!sep) {
            continue;
        }
        *sep = '\0';
        trim_inplace(line);
        if (strcmp(line, key) != 0) {
            continue;
        }
        strncpy(out, sep + 1, outlen - 1);
        out[outlen - 1] = '\0';
        trim_inplace(out);
        found = 0;
        break;
    }
    fclose(f);
    return found;
}

static int pop_dir(char *path) {
    char *slash = strrchr(path, '/');
    if (!slash || slash == path) {
        return -1;
    }
    *slash = '\0';
    return 0;
}

static void alert(const char *message) {
    char cmd[PATH_MAX * 2];
    char escaped[PATH_MAX];
    size_t j = 0;
    for (size_t i = 0; message[i] != '\0' && j + 2 < sizeof(escaped); i++) {
        if (message[i] == '\\' || message[i] == '"') {
            escaped[j++] = '\\';
        }
        escaped[j++] = message[i];
    }
    escaped[j] = '\0';
    snprintf(
        cmd,
        sizeof(cmd),
        "osascript -e 'display alert \"RESONANCE\" message \"%s\"' >/dev/null 2>&1",
        escaped
    );
    system(cmd);
}

static int open_log(char *log_path, size_t log_len) {
    const char *home = getenv("HOME");
    if (!home || !home[0]) {
        return -1;
    }
    char dir[PATH_MAX];
    snprintf(dir, sizeof(dir), "%s/.simple_audio_player", home);
    if (mkdir(dir, 0755) != 0 && errno != EEXIST) {
        return -1;
    }
    snprintf(log_path, log_len, "%s/launch.log", dir);
    FILE *log = fopen(log_path, "a");
    if (!log) {
        return -1;
    }
    time_t now = time(NULL);
    struct tm tm_now;
    localtime_r(&now, &tm_now);
    char stamp[64];
    strftime(stamp, sizeof(stamp), "%Y-%m-%d %H:%M:%S", &tm_now);
    fprintf(log, "\n---- RESONANCE %s ----\n", stamp);
    fflush(log);
    int fd = fileno(log);
    dup2(fd, STDOUT_FILENO);
    dup2(fd, STDERR_FILENO);
    fclose(log);
    setvbuf(stdout, NULL, _IONBF, 0);
    setvbuf(stderr, NULL, _IONBF, 0);
    return 0;
}

int main(void) {
    char exe[PATH_MAX];
    uint32_t size = sizeof(exe);
    if (_NSGetExecutablePath(exe, &size) != 0) {
        alert("Не удалось определить путь к приложению.");
        return 1;
    }
    char resolved[PATH_MAX];
    if (!realpath(exe, resolved)) {
        alert("Не удалось открыть исполняемый файл приложения.");
        return 1;
    }

    char project[PATH_MAX];
    strncpy(project, resolved, sizeof(project) - 1);
    project[sizeof(project) - 1] = '\0';
    /* .../RESONANCE.app/Contents/MacOS/RESONANCE -> project root */
    if (pop_dir(project) || pop_dir(project) || pop_dir(project) || pop_dir(project)) {
        alert("Приложение должно лежать в папке проекта, рядом с main.py.");
        return 1;
    }

    char main_py[PATH_MAX];
    snprintf(main_py, sizeof(main_py), "%s/main.py", project);
    if (access(main_py, R_OK) != 0) {
        alert("Не найден main.py. Оставьте RESONANCE.app в папке проекта.");
        return 1;
    }

    char venv_python[PATH_MAX];
    snprintf(venv_python, sizeof(venv_python), "%s/.venv/bin/python", project);
    if (access(venv_python, X_OK) != 0) {
        alert("Не найден .venv/bin/python в папке проекта.");
        return 1;
    }

    char base_prefix[PATH_MAX];
    char cfg[PATH_MAX];
    snprintf(cfg, sizeof(cfg), "%s/.venv/pyvenv.cfg", project);
    if (read_cfg_value(cfg, "base-prefix", base_prefix, sizeof(base_prefix)) != 0) {
        strncpy(
            base_prefix,
            "/Library/Frameworks/Python.framework/Versions/3.14",
            sizeof(base_prefix) - 1
        );
        base_prefix[sizeof(base_prefix) - 1] = '\0';
    }

    char app_bundle[PATH_MAX];
    strncpy(app_bundle, resolved, sizeof(app_bundle) - 1);
    app_bundle[sizeof(app_bundle) - 1] = '\0';
    if (pop_dir(app_bundle) || pop_dir(app_bundle) || pop_dir(app_bundle)) {
        alert("Повреждена структура RESONANCE.app.");
        return 1;
    }
    char bootstrap[PATH_MAX];
    snprintf(bootstrap, sizeof(bootstrap), "%s/Contents/Resources/bootstrap.py", app_bundle);
    if (access(bootstrap, R_OK) != 0) {
        alert("В приложении нет bootstrap.py. Соберите его заново.");
        return 1;
    }

    const char *old_path = getenv("PATH");
    char pathbuf[PATH_MAX * 4];
    snprintf(
        pathbuf,
        sizeof(pathbuf),
        "%s/.venv/bin:/opt/homebrew/bin:/usr/local/bin:%s",
        project,
        old_path ? old_path : "/usr/bin:/bin:/usr/sbin:/sbin"
    );
    setenv("PATH", pathbuf, 1);
    setenv("PYTHONUNBUFFERED", "1", 1);
    setenv("PYTHONNOUSERSITE", "1", 1);
    setenv("PYTHONHOME", base_prefix, 1);
    {
        char venv[PATH_MAX];
        snprintf(venv, sizeof(venv), "%s/.venv", project);
        setenv("VIRTUAL_ENV", venv, 1);
    }
    setenv("RESONANCE_PROJECT", project, 1);
    setenv("RESONANCE_PYTHON", venv_python, 1);

    if (chdir(project) != 0) {
        alert("Не удалось открыть папку проекта.");
        return 1;
    }

    char log_path[PATH_MAX];
    log_path[0] = '\0';
    open_log(log_path, sizeof(log_path));

    char *args[] = {resolved, bootstrap, NULL};
    int rc = Py_BytesMain(2, args);
    if (rc != 0) {
        char message[PATH_MAX];
        if (log_path[0]) {
            snprintf(
                message,
                sizeof(message),
                "Программа завершилась с ошибкой (код %d). Подробности: %s",
                rc,
                log_path
            );
        } else {
            snprintf(message, sizeof(message), "Программа завершилась с ошибкой (код %d).", rc);
        }
        alert(message);
    }
    return rc;
}
