/* Freeze wall time in a repository test without changing elapsed-time clocks. */
#define _GNU_SOURCE
#include <stdlib.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

static int fixed_time(time_t *value)
{
    const char *setting = getenv("VE_TEST_EPOCH");
    char *end;
    if (setting == NULL || *setting == '\0')
        return 0;
    long long seconds = strtoll(setting, &end, 10);
    if (*end != '\0' || seconds < 0 || seconds > 4102444800LL)
        return 0;
    *value = (time_t)seconds;
    return 1;
}

int clock_gettime(clockid_t clock, struct timespec *result)
{
    time_t seconds;
    if (clock != CLOCK_REALTIME || !fixed_time(&seconds))
        return (int)syscall(SYS_clock_gettime, clock, result);
    result->tv_sec = seconds;
    result->tv_nsec = 0;
    return 0;
}

time_t time(time_t *result)
{
    struct timespec value;
    if (clock_gettime(CLOCK_REALTIME, &value) < 0)
        return (time_t)-1;
    if (result != NULL)
        *result = value.tv_sec;
    return value.tv_sec;
}

int gettimeofday(struct timeval *result, void *zone)
{
    time_t seconds;
    if (zone != NULL || !fixed_time(&seconds))
        return (int)syscall(SYS_gettimeofday, result, zone);
    result->tv_sec = seconds;
    result->tv_usec = 0;
    return 0;
}
