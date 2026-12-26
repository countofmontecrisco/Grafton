#pragma once
#include <json-c/json.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#define APP "grafton"
#define LABEL "dev." APP ".v1"
const char *runtime_path(void);
#define TOOL ((char *)runtime_path())
void control(int argc, char **args);
void admit(int cpus, int mib);
#define ARGS(...) ((char *[]){TOOL, __VA_ARGS__, NULL})
typedef struct json_object J;
#define get(o, k) json_object_object_get(o, k)
#define add(o, k, v) json_object_object_add(o, k, v)
#define str(s) json_object_new_string(s)
#define type(o, t) json_object_is_type(o, json_type_##t)
#define encode(o)                                                                                  \
    json_object_to_json_string_ext(o, JSON_C_TO_STRING_PLAIN | JSON_C_TO_STRING_NOSLASHESCAPE)
#define eq(a, b) (strcmp(a, b) == 0)

extern bool machine;
_Noreturn void fail(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
bool valid(const char *s);
int number(const char *s, int min, int max);
void launch(char **args);
pid_t spawn(char **args, int in, int out);
void finish(pid_t pid);
J *capture(char **args);
void invoke(char **args);
J *lookup(char *id, const char *created, bool managed);
void check(J *vm);
void ready(char *id, J *vm);
void listing(bool images);
void serve(char *id, int argc, char **argv);
int peer_matches(pid_t pid, int fd, int port);
void protect_terminal(void);
