#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAX_WORD 16

struct entry {
    char word[MAX_WORD];
    int count;
};

static struct entry *entries;
static int used, room;

static void count_word(const char *word) {
    for (int i = 0; i < used; i++) {
        if (strcmp(entries[i].word, word) == 0) {
            entries[i].count++;
            return;
        }
    }
    if (used > room) {
        room = room * 2;
        entries = realloc(entries, room * sizeof *entries);
    }
    strcpy(entries[used].word, word);
    entries[used++].count = 1;
}

int main(int argc, char **argv) {
    FILE *in = argc > 1 ? fopen(argv[1], "r") : stdin;
    char word[MAX_WORD];
    int length = 0;
    int c;
    room = 8;
    entries = malloc(room * sizeof *entries);
    while ((c = fgetc(in)) != EOF) {
        if (isalpha(c)) {
            word[length++] = tolower(c);
        } else if (length > 0) {
            word[length] = 0;
            count_word(word);
            length = 0;
        }
    }
    for (int i = 0; i < used; i++)
        printf("%d %s\n", entries[i].count, entries[i].word);
    return 0;
}
