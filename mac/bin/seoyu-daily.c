// launchd entry for the daily job. A compiled binary so Login Items shows "seoyu-daily"
// and Full Disk Access can be granted to it (a bash wrapper is denied ~/Documents).
#include <unistd.h>
#include <stdio.h>
#include <stdlib.h>
int main(int argc, char **argv) {
    const char *skill = getenv("SEOYU_DAILY_SKILL");
    if (!skill && argc > 1) skill = argv[1];
    if (!skill) {
        fprintf(stderr, "seoyu-daily: set SEOYU_DAILY_SKILL or pass a skill script path\n");
        return 2;
    }
    execl("/bin/bash", "bash", skill, (char *)0);
    perror("seoyu-daily: exec");
    return 1;
}
