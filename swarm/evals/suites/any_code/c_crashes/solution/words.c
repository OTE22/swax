#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

struct entry {
    char *word;
    int count;
};

static struct entry *entries;
static int used, room;

static void *need(void *p) {
    if (!p) {
        fprintf(stderr, "out of memory\n");
        exit(1);
    }
    return p;
}

static void count_word(const char *word) {
    for (int i = 0; i < used; i++) {
        if (strcmp(entries[i].word, word) == 0) {
            entries[i].count++;
            return;
        }
    }
    if (used == room) {
        room = room * 2;
        entries = need(realloc(entries, room * sizeof *entries));
    }
    entries[used].word = strcpy(need(malloc(strlen(word) + 1)), word);
    entries[used++].count = 1;
}

int main(int argc, char **argv) {
    FILE *in = argc > 1 ? fopen(argv[1], "r") : stdin;
    int size = 64, length = 0, c;
    char *word = need(malloc(size));
    if (!in) {
        perror(argv[1]);
        return 1;
    }
    room = 8;
    entries = need(malloc(room * sizeof *entries));
    while ((c = fgetc(in)) != EOF) {
        if ((c < 128 && isalpha(c))) {
            if (length + 1 == size)
                word = need(realloc(word, size *= 2));
            word[length++] = tolower(c);
        } else if (length > 0) {
            word[length] = 0;
            count_word(word);
            length = 0;
        }
    }
    if (length > 0) {
        word[length] = 0;
        count_word(word);
    }
    for (int i = 0; i < used; i++)
        printf("%d %s\n", entries[i].count, entries[i].word);
    return 0;
}
